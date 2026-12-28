"""Managed Kimi quota, credential confinement and per-job thinking controls."""

import json
from types import SimpleNamespace

import pytest

from subtask.engines import kimi


def account(tmp_path, monkeypatch, base="https://api.kimi.ai/coding/v1", key="oauth/account"):
    home = tmp_path / "kimi"
    (home / "credentials").mkdir(parents=True)
    (home / "config.toml").write_text(
        f'[providers."managed:kimi-code"]\nbase_url = "{base}"\n'
        f'[providers."managed:kimi-code".oauth]\nstorage = "file"\nkey = "{key}"\n'
    )
    (home / "credentials/account.json").write_text(json.dumps({"access_token": "private-test-token"}))
    monkeypatch.setenv("KIMI_CODE_HOME", str(home))
    return home


def test_live_shape_uses_tightest_window_and_reset():
    reading = kimi.parse_capacity(
        {
            "usages": {
                "limit_5h": {"used_ratio": 0.0056, "reset_time": "2026-10-22T23:00:31Z"},
                "limit_7d": {"used_ratio": 0.1023, "reset_time": "2026-10-25T16:00:31Z"},
            },
        }
    )
    assert reading.value == pytest.approx(89.77)
    assert reading.resets_at == 1792944031
    assert reading.confidence == "high"
    assert "limit_5h 99.4%" in reading.note


def test_exhausted_short_window_prevents_using_free_week():
    reading = kimi.parse_capacity(
        {
            "usages": {
                "limit_5h": {"used_ratio": 1},
                "limit_7d": {"used_ratio": 0.1},
            }
        }
    )
    assert reading.value == 0


def test_monthly_quota_is_also_binding():
    reading = kimi.parse_capacity(
        {
            "usages": {
                "limit_7d": {"used_ratio": 0.1},
                "month_code": {"used_ratio": 0.95},
            }
        }
    )
    assert reading.value == pytest.approx(5)


def test_limit_month_windows_are_binding_over_free_5h_window():
    """T-1021314: live Kimi /usages uses limit_month_total / limit_month_code keys."""
    reading = kimi.parse_capacity(
        {
            "usages": {
                "limit_5h": {"used_ratio": 0, "reset_time": "2026-12-28T20:00:30Z"},
                "limit_month_total": {"used_ratio": 1, "reset_time": "2027-01-16T16:00:51Z"},
                "limit_month_code": {"used_ratio": 1, "reset_time": "2027-01-16T16:00:51Z"},
            }
        }
    )
    assert reading.value == 0.0
    assert "limit_month_code 0.0% free" in reading.note
    assert "resets 2027-01-16T16:00:51Z" in reading.note


def test_exhausted_tiebreak_picks_latest_reset_and_reads_future_window_keys():
    reading = kimi.parse_capacity(
        {
            "usages": {
                "limit_5h": {"used_ratio": 1, "reset_time": "2026-12-28T20:00:30Z"},
                "limit_billing_cycle": {"used_ratio": 1, "reset_time": "2027-01-16T16:00:51Z"},
            }
        }
    )
    assert reading.value == 0.0
    assert "resets 2027-01-16T16:00:51Z" in reading.note


def test_legacy_counters_include_short_windows():
    reading = kimi.parse_capacity(
        {
            "usage": {"limit": "100", "remaining": "90"},
            "limits": [{"detail": {"limit": "100", "remaining": "2"}}],
        }
    )
    assert reading.value == 2


@pytest.mark.parametrize("ratio", [True, -0.1, 1.1, "0.1", None, float("nan"), float("inf")])
def test_bad_ratios_are_not_free_capacity(ratio):
    with pytest.raises((ValueError, TypeError)):
        kimi.parse_capacity({"usages": {"limit_7d": {"used_ratio": ratio}}})


@pytest.mark.parametrize("payload", [{}, [], {"usage": {"limit": 0, "remaining": 0}}])
def test_missing_or_invalid_response_does_not_mean_full_capacity(payload):
    with pytest.raises((ValueError, TypeError, AttributeError)):
        kimi.parse_capacity(payload)


def test_current_kimi_home_authentication(tmp_path, monkeypatch):
    account(tmp_path, monkeypatch)
    assert kimi.Kimi().auth_state() == "present"


@pytest.mark.parametrize("seconds_remaining", [-100, 5])
def test_expired_token_needs_cli_refresh_without_http_or_auth_mutation(
    tmp_path, monkeypatch, seconds_remaining
):
    home = account(tmp_path, monkeypatch)
    path = home / "credentials/account.json"
    path.write_text(
        json.dumps(
            {
                "access_token": "private-test-token",
                "refresh_token": "private-refresh-token",
                "expires_at": kimi.time.time() + seconds_remaining,
            }
        )
    )
    before = path.read_bytes()
    monkeypatch.setattr(kimi.urllib.request, "build_opener", lambda *a: pytest.fail("expired token sent"))
    assert kimi.Kimi().auth_state() == "present"
    reading = kimi.Kimi().capacity()
    assert reading.value is None and reading.confidence == "none"
    assert "refresh" in reading.note and "401" not in reading.note
    assert "private-test-token" not in reading.note
    assert "private-refresh-token" not in reading.note
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "base,key",
    [
        ("https://untrusted.example/coding/v1", "oauth/account"),
        ("https://api.kimi.ai/coding/v1", "oauth/../../secret"),
    ],
)
def test_token_cannot_be_sent_to_custom_host_or_read_outside_credentials(tmp_path, monkeypatch, base, key):
    account(tmp_path, monkeypatch, base, key)
    monkeypatch.setattr(kimi.urllib.request, "build_opener", lambda *a: pytest.fail("must not request"))
    reading = kimi.Kimi().capacity()
    assert reading.value is None
    assert "private-test-token" not in reading.note


def test_capacity_requests_authenticated_endpoint_without_redirects(tmp_path, monkeypatch):
    account(tmp_path, monkeypatch)
    seen = {}

    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, limit):
            return b'{"usages":{"limit_7d":{"used_ratio":0.1}}}'

    class Opener:
        def open(self, request, timeout):
            seen.update(url=request.full_url, headers=dict(request.header_items()), timeout=timeout)
            return Reply()

    def opener(handler):
        assert isinstance(handler, kimi._NoRedirect)
        assert handler.redirect_request(None, None, 302, None, None, "https://untrusted.example") is None
        return Opener()

    monkeypatch.setattr(kimi.urllib.request, "build_opener", opener)
    reading = kimi.Kimi().capacity()
    assert reading.value == 90
    assert seen["url"] == "https://api.kimi.ai/coding/v1/usages"
    assert seen["headers"]["Authorization"] == "Bearer private-test-token"
    assert seen["headers"]["User-agent"].startswith("KimiCLI/")


def test_auth_failure_stays_unknown_and_does_not_log_provider_body(tmp_path, monkeypatch):
    account(tmp_path, monkeypatch)

    class Opener:
        def open(self, request, timeout):
            raise kimi.urllib.error.HTTPError(request.full_url, 401, "private-test-token", {}, None)

    monkeypatch.setattr(kimi.urllib.request, "build_opener", lambda *a: Opener())
    reading = kimi.Kimi().capacity()
    assert reading.value is None
    assert "401" in reading.note
    assert "private-test-token" not in reading.note


def test_fresh_k3_job_gets_requested_low_without_global_mutation(tmp_path, monkeypatch):
    from subtask.engines.base import CliAdapter

    env = {"KIMI_MODEL_THINKING_EFFORT": "max"}
    ctx = SimpleNamespace(spec={"effort": "low"}, env=env, resume=None, folder=tmp_path, prompt="test")
    monkeypatch.setattr(CliAdapter, "run", lambda self, context: context.env)
    assert kimi.Kimi().run(ctx)["KIMI_MODEL_THINKING_EFFORT"] == "low"
    assert env["KIMI_MODEL_THINKING_EFFORT"] == "max"
    assert kimi.Kimi().argv(ctx)[2:4] == ["stream-json", "-m"]
    assert "kimi-code/k3.2-flash" in kimi.Kimi().argv(ctx)


@pytest.mark.parametrize(
    ("model", "requested", "effective"),
    [
        (None, "medium", "high"),
        (None, "xhigh", "max"),
        ("kimi-code/k3.2-flash", "medium", "high"),
        ("kimi-code/k3-256k", "medium", "high"),
        ("kimi-code/k3", "xhigh", "max"),
        ("custom/model", "medium", "medium"),
    ],
)
def test_fresh_and_resumed_jobs_use_compatible_effort(tmp_path, monkeypatch, model, requested, effective):
    from subtask.engines.base import CliAdapter

    monkeypatch.setattr(CliAdapter, "run", lambda self, context: context.env)
    adapter = kimi.Kimi()
    spec = {"effort": requested, "model": model}
    first = SimpleNamespace(spec=spec, env={}, resume=None, folder=tmp_path, prompt="first")
    assert adapter.run(first)["KIMI_MODEL_THINKING_EFFORT"] == effective
    assert json.loads((tmp_path / "kimi-thinking.json").read_text()) == {
        "v": 2,
        "effort": requested,
        "effective_effort": effective,
    }
    resumed = SimpleNamespace(spec=spec, env={}, resume="session", folder=tmp_path, prompt="next")
    assert adapter.run(resumed)["KIMI_MODEL_THINKING_EFFORT"] == effective


def test_v1_session_keeps_its_original_effort(tmp_path, monkeypatch):
    from subtask.engines.base import CliAdapter

    monkeypatch.setattr(CliAdapter, "run", lambda self, context: context.env)
    (tmp_path / "kimi-thinking.json").write_text('{"v":1,"effort":"medium"}')
    ctx = SimpleNamespace(spec={"effort": "medium"}, env={}, resume="session", folder=tmp_path, prompt="next")
    assert kimi.Kimi().run(ctx)["KIMI_MODEL_THINKING_EFFORT"] == "medium"


def test_resume_refuses_inconsistent_effective_effort(tmp_path, monkeypatch):
    from subtask.engines.base import CliAdapter

    monkeypatch.setattr(CliAdapter, "run", lambda *args: pytest.fail("CLI must not start"))
    (tmp_path / "kimi-thinking.json").write_text('{"v":2,"effort":"medium","effective_effort":"low"}')
    ctx = SimpleNamespace(spec={"effort": "medium"}, env={}, resume="session", folder=tmp_path, prompt="next")
    with pytest.raises(ValueError, match="Invalid recorded Kimi thinking effort"):
        kimi.Kimi().run(ctx)


def test_resume_preserves_existing_model_and_effort(tmp_path, monkeypatch):
    from subtask.engines.base import CliAdapter

    ctx = SimpleNamespace(
        spec={"effort": "low"}, env={"test": "kept"}, resume="old-session", folder=tmp_path, prompt="test"
    )
    monkeypatch.setattr(CliAdapter, "run", lambda self, context: context.env)
    assert kimi.Kimi().run(ctx) == {"test": "kept"}
    assert "-m" not in kimi.Kimi().argv(ctx)
    assert not (tmp_path / "kimi-thinking.json").exists()


@pytest.mark.parametrize("original", ["low", "high"])
def test_resume_keeps_the_effort_actually_pinned_at_session_start(tmp_path, monkeypatch, original):
    from subtask.engines.base import CliAdapter

    monkeypatch.setattr(CliAdapter, "run", lambda self, context: context.env)
    adapter = kimi.Kimi()
    first = SimpleNamespace(spec={"effort": original}, env={}, resume=None, folder=tmp_path, prompt="first")
    assert adapter.run(first)["KIMI_MODEL_THINKING_EFFORT"] == original
    inherited = {"KIMI_MODEL_THINKING_EFFORT": "max", "keep": "yes"}
    resumed = SimpleNamespace(
        spec={"effort": original}, env=inherited, resume="same-session", folder=tmp_path, prompt="next"
    )
    assert adapter.run(resumed) == {"KIMI_MODEL_THINKING_EFFORT": original, "keep": "yes"}
    assert inherited["KIMI_MODEL_THINKING_EFFORT"] == "max"
    assert "-m" not in adapter.argv(resumed)


@pytest.mark.parametrize("contents", ["not json", "{}", '{"v":1,"effort":"invalid"}'])
def test_resume_refuses_invalid_session_effort_before_starting_cli(tmp_path, monkeypatch, contents):
    from subtask.engines.base import CliAdapter

    monkeypatch.setattr(CliAdapter, "run", lambda *args: pytest.fail("CLI must not start"))
    (tmp_path / "kimi-thinking.json").write_text(contents)
    ctx = SimpleNamespace(
        spec={"effort": "low"}, env={}, resume="same-session", folder=tmp_path, prompt="next"
    )
    with pytest.raises(ValueError, match="Invalid recorded Kimi thinking effort"):
        kimi.Kimi().run(ctx)


@pytest.mark.parametrize("effort", ["invalid", 3, ["low"]])
def test_fresh_invalid_effort_never_starts_cli_or_records_state(tmp_path, monkeypatch, effort):
    from subtask.engines.base import CliAdapter

    monkeypatch.setattr(CliAdapter, "run", lambda *args: pytest.fail("CLI must not start"))
    ctx = SimpleNamespace(spec={"effort": effort}, env={}, resume=None, folder=tmp_path, prompt="first")
    with pytest.raises(ValueError, match="Invalid Kimi thinking effort"):
        kimi.Kimi().run(ctx)
    assert not (tmp_path / "kimi-thinking.json").exists()


def test_resume_refuses_recorded_effort_that_disagrees_with_original_job(tmp_path, monkeypatch):
    from subtask.engines.base import CliAdapter

    monkeypatch.setattr(CliAdapter, "run", lambda *args: pytest.fail("CLI must not start"))
    (tmp_path / "kimi-thinking.json").write_text('{"v":1,"effort":"max"}')
    ctx = SimpleNamespace(
        spec={"effort": "low"}, env={}, resume="same-session", folder=tmp_path, prompt="next"
    )
    with pytest.raises(ValueError, match="Invalid recorded Kimi thinking effort"):
        kimi.Kimi().run(ctx)


def test_usages_payload_ignores_missing_legacy_remaining():
    reading = kimi.parse_capacity(
        {
            "usage": {"limit": "100", "used": "100"},
            "usages": {
                "limit_5h": {"used_ratio": 1.0, "reset_time": "2026-12-20T22:00:31Z"},
                "limit_7d": {"used_ratio": 0.2, "reset_time": "2026-12-27T16:00:31Z"},
            },
        }
    )
    assert reading.value == 0.0
    assert reading.resets_at == 1797804031
    assert "resets 2026-12-20T22:00:31Z" in reading.note


def test_capacity_uses_kimi_api_key_when_cli_token_expired(tmp_path, monkeypatch):
    from subtask import config

    home = account(tmp_path, monkeypatch)
    (home / "credentials/account.json").write_text(
        json.dumps({"access_token": "expired", "expires_at": kimi.time.time() - 60})
    )
    monkeypatch.setattr(config, "load_secrets", lambda: {"KIMI_API_KEY": "sk-kimi-live-test"})
    seen = {}

    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, limit):
            return b'{"usage":{"limit":"100","remaining":"100"},"usages":{"limit_5h":{"used_ratio":0,"reset_time":"2026-12-20T22:00:31Z"}}}'

    class Opener:
        def open(self, request, timeout):
            seen["url"] = request.full_url
            seen["auth"] = dict(request.header_items())["Authorization"]
            return Reply()

    monkeypatch.setattr(kimi.urllib.request, "build_opener", lambda *a: Opener())
    reading = kimi.Kimi().capacity()
    assert reading.value == 100.0
    assert reading.confidence == "high"
    assert seen["url"] == "https://api.kimi.com/coding/v1/usages"
    assert seen["auth"] == "Bearer sk-kimi-live-test"
    assert "resets 2026-12-20T22:00:31Z" in reading.note


def test_argv_passes_empty_skills_dir_for_fresh_and_resumed_jobs(tmp_path, monkeypatch):
    home = tmp_path / "kimi"
    monkeypatch.setenv("KIMI_CODE_HOME", str(home))
    adapter = kimi.Kimi()
    expected = str(home / "empty-skills")

    for resume in (None, "ses-123"):
        ctx = SimpleNamespace(spec={"effort": "low"}, env={}, resume=resume, folder=tmp_path, prompt="test")
        argv = adapter.argv(ctx)
        idx = argv.index("--skills-dir")
        assert argv[idx + 1] == expected
        assert idx < argv.index("-p")
        assert (home / "empty-skills").is_dir()
