# Python Testing & Property-Based Testing Guidelines (`acp-factory`)

Apply these repo-specific testing conventions when writing or updating tests under `tests/`:

## Property-Based Testing (`hypothesis`)
- `hypothesis` is installed in the `dev` dependency group, with `default` (`max_examples=50`) and `ci` (`max_examples=500`) profiles configured in `tests/conftest.py`.
- Use `@given(...)` for pure, deterministic seams: parsers, renderers/serializers, config/env sanitizers, and state-machine transitions (see `tests/test_task_properties.py` for canonical examples).
- Verify **caller contracts** before writing a property so strategies are **sound** (only inputs the code can actually receive) and ~90% complete rather than brittle or over-constrained.
- Assert **invariants**, not re-implemented production logic:
  - **Round-trip / inverse**: `parse(render(x)) == x`, `add`/`remove`, `encode`/`decode`
  - **Idempotence / metamorphic**: `strip(strip(x)) == strip(x)` or relational invariants across inputs
  - **Differential / oracle**: optimized or complex implementation agrees with a simple reference model
  - **No-crash / domain bounds**: arbitrary text never raises unhandled exceptions or produces negative/NaN counters
  - **Security invariants**: sanitized environments never leak secret-matching keys regardless of casing
  - **Stateful (`RuleBasedStateMachine`)**: for mutable classes whose bugs depend on call order, use `@rule`, `@invariant`, and `@precondition` with a simple `list`/`dict` oracle (exposed as `TestFoo = FooMachine.TestCase`).
- Reach for `st.from_regex`, `st.from_lark`, or `st.functions` when they fit naturally; pin any confirmed bug's minimal falsifying input with `@example(...)`.
- Keep default strategies fast and bounded so `uv run --frozen pytest -n auto -m 'not slow'` (and `diff_mutate.py`'s 8s per-mutant timeout) stays quick; mark heavy or stateful fuzz tests with `@pytest.mark.slow`.
- Do **not** use Hypothesis for I/O, subprocess, or GitHub CLI integration tests.

## Preventing Mock Drift
- Prefer typed `Protocol` fakes (e.g. fake adapters) or `unittest.mock.create_autospec(..., spec_set=True)` over bare `MagicMock` or `SimpleNamespace`, so signature or attribute changes fail loudly instead of passing against stale mocks.
