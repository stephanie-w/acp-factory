# Python Testing & Property-Based Testing Guidelines (`acp-factory`)

Apply these repo-specific testing conventions when writing or updating tests under `tests/`:

## Property-Based Testing (`hypothesis`)
- `hypothesis` is installed in the `dev` dependency group, with `default` (`max_examples=50`) and `ci` (`max_examples=500`) profiles configured in `tests/conftest.py`.
- Use `@given(...)` for pure, deterministic seams: parsers, renderers/serializers, config/env sanitizers, and state-machine transitions (see `tests/test_task_properties.py` for canonical examples).
- Assert **invariants**, not re-implemented production logic:
  - **Round-trip**: `parse(render(x)) == x`
  - **Idempotence**: `strip(strip(x)) == strip(x)`
  - **No-crash / domain bounds**: arbitrary text never raises unhandled exceptions or produces negative/NaN counters
  - **Security invariants**: sanitized environments never leak secret-matching keys regardless of casing
- Keep strategies fast and bounded so `uv run --frozen pytest -n auto -m 'not slow'` stays quick; mark heavy/long-running fuzz tests with `@pytest.mark.slow`.
- Do **not** use Hypothesis for I/O, subprocess, or GitHub CLI integration tests.

## Preventing Mock Drift
- Prefer typed `Protocol` fakes (e.g. fake adapters) or `unittest.mock.create_autospec(..., spec_set=True)` over bare `MagicMock` or `SimpleNamespace`, so signature or attribute changes fail loudly instead of passing against stale mocks.
