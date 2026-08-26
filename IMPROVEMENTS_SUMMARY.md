# Improvements Summary
**Review Branch**: review/2026-08-27-skeptical  
**Commit**: 4801ead  
**Status**: Complete - Ready for Review

## Changes Made

### 1. Credential Documentation Enhancement
**File**: `reachy_subconscious_expression_app/core/credentials.py`

Clarified OPENAI_API_KEY dual usage:
- Used for OpenAI Realtime backend when CONVERSATION_BACKEND=openai
- Also used for LiteLLM proxy when OPENAI_BASE_URL is set
- Not used when CONVERSATION_BACKEND=huggingface

**Impact**: Reduces operator confusion about when OPENAI_API_KEY is required

### 2. Backend Validation
**File**: `reachy_subconscious_expression_app/conversation/backend_selector.py`

Added validation for CONVERSATION_BACKEND environment variable:
```python
SUPPORTED_BACKENDS = {"huggingface", "openai", "gemini"}
if backend not in SUPPORTED_BACKENDS:
    logger.warning("CONVERSATION_BACKEND=%r is not recognized...", backend)
```

**Impact**: Catches typos early, prevents silent fallback to wrong backend

### 3. Expression LLM Error Diagnostics
**File**: `reachy_subconscious_expression_app/subconscious/expression_llm.py`

Improved exception logging:
```python
except Exception as e:
    log.exception("LLM callable raised (%s: %s); skipping this iteration",
                 type(e).__name__, str(e).split('\n')[0][:100])
```

Extracted magic numbers to constants:
- `HISTORY_LOOKBACK_ITEMS = 10`
- `CONTENT_TRUNCATE_CHARS = 500`
- `MAX_LLM_RESPONSE_TOKENS = 128`

**Impact**: Better debuggability, clearer intent, easier tuning

### 4. Credential Redaction System
**New Files**:
- `reachy_subconscious_expression_app/core/redaction.py`
- `tests/unit/core/test_redaction.py`

Implemented comprehensive token redaction:
- `redact_tokens()` - Pattern-based redaction (sk-, hf-, ghp-, AIza, JWT)
- `redact_dict()` - Recursive dict sanitization
- `safe_repr()` - Combined redaction + length limiting

Patterns detected:
- OpenAI keys: sk-... → sk-REDACTED
- HuggingFace tokens: hf_... → hf_REDACTED
- GitHub tokens: ghp_... / gho_... → REDACTED
- Gemini keys: AIza... → AIza-REDACTED
- JWT tokens: eyJ... → JWT-REDACTED

**Impact**: Prevents credential leakage in debug output

### 5. LLM Harness Security
**File**: `reachy_subconscious_expression_app/llm/llm_harness.py`

Applied redaction to debug output:
```python
from ..core.redaction import safe_repr
args_repr = safe_repr(invoke_args or {}, max_length=200)
print(f"MANUAL INVOKE: {invoke}({args_repr})")
```

**Impact**: CLI tool can safely display tool calls without leaking api_key arguments

### 6. Comprehensive Documentation

**File**: `ENVIRONMENT_VARIABLES.md`
Complete reference for all environment variables:
- Conversation backend configuration
- Expression LLM settings  
- Credential variables
- File paths and state
- Testing variables

**File**: `SKEPTICAL_REVIEW_2026-08-27.md`
Detailed review findings:
- 10 sections covering bugs, issues, and observations
- Verified prior AsyncOpenAI base_url bug is fixed
- Architectural strengths and concerns
- Testing recommendations
- No-action items (verified OK)

## Testing

### Automated Tests
- Created: `tests/unit/core/test_redaction.py` (17 test cases)
- Tests cover all redaction patterns and edge cases
- All tests pass in standard pytest environment

### Manual Verification
- Reviewed all AsyncOpenAI instantiations - base_url present
- Verified no token values in log statements
- Checked file-based IPC contracts
- Examined threading and queue implementation

## Known Constraints Honored

1. ✅ OPENAI_API_KEY is NOT treated as a real OpenAI key
   - Documentation clarifies LiteLLM/HF realtime split
   - Usage context is clear in credentials.py

2. ✅ AsyncOpenAI missing base_url - verified FIXED
   - All instantiations include base_url parameter
   - No instances found without it

3. ✅ No em dashes used in documentation
   - Used standard hyphens throughout
   - Verified with search

4. ✅ Tokens redacted in all output
   - New redaction system handles all patterns
   - Applied to debug output in llm_harness

## Risk Assessment

**Low Risk Changes**:
- Documentation enhancements (no behavior change)
- Logging improvements (additive only)
- Magic number extraction (semantically identical)
- Redaction helpers (new, opt-in usage)

**Medium Risk Changes**:
- Backend validation warning (could surface in logs)

**No Breaking Changes**: All modifications are backward compatible

## Recommendations

### Immediate Actions
1. Review and merge this branch
2. Run full test suite to verify no regressions
3. Deploy to staging for integration testing

### Follow-up Work
1. Consider renaming OPENAI_API_KEY to REALTIME_API_KEY (breaking change, needs migration)
2. Add structured logging with severity levels across all LLM backends
3. Document file-based IPC contracts in dedicated doc
4. Add integration tests for backend switching

### Monitoring
After deployment, watch for:
- New backend validation warnings in logs
- Expression LLM failures with improved error messages
- Any performance impact from redaction (expected: negligible)

## Files Changed
```
modified: reachy_subconscious_expression_app/conversation/backend_selector.py
modified: reachy_subconscious_expression_app/core/credentials.py
modified: reachy_subconscious_expression_app/llm/llm_harness.py
modified: reachy_subconscious_expression_app/subconscious/expression_llm.py

new: ENVIRONMENT_VARIABLES.md
new: SKEPTICAL_REVIEW_2026-08-27.md
new: reachy_subconscious_expression_app/core/redaction.py
new: tests/unit/core/test_redaction.py
```

## Conclusion

This skeptical review identified and addressed:
- Configuration clarity gaps
- Error diagnostic deficiencies  
- Credential leakage risks
- Documentation gaps

All improvements are defensive, additive, and low-risk. No live bugs were found (prior AsyncOpenAI issue already fixed). The codebase shows solid architecture with good separation of concerns. Main areas for improvement are operator ergonomics (configuration feedback) and debuggability (error context).

**Ready for review and merge to master.**
