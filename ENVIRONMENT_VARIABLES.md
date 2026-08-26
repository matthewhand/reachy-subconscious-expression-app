# Environment Variables Reference

Comprehensive guide to environment variables used by the Reachy Subconscious Expression App.

## Conversation Backend

### CONVERSATION_BACKEND
**Values**: `openai` (default), `huggingface`, `gemini`  
**Description**: Selects which realtime conversation backend to use  
**Notes**: 
- `openai` requires OPENAI_API_KEY
- `huggingface` requires HF_TOKEN and uses HuggingFace Inference
- `gemini` requires GEMINI_API_KEY

### OPENAI_API_KEY
**Format**: `sk-...`  
**Description**: API key for OpenAI Realtime backend OR LiteLLM proxy  
**Used when**: 
- CONVERSATION_BACKEND=openai (required)
- OPENAI_BASE_URL is set (used as LiteLLM proxy key)
**Not used when**: CONVERSATION_BACKEND=huggingface

### OPENAI_BASE_URL
**Format**: URL  
**Example**: `https://router.example.com/v1`  
**Description**: Custom OpenAI-compatible endpoint (e.g., LiteLLM proxy)  
**Default**: `https://api.openai.com/v1`  
**Notes**: When set, OPENAI_API_KEY is sent to this endpoint instead of OpenAI

### HF_TOKEN
**Format**: `hf_...`  
**Description**: Hugging Face token for Inference API and model downloads  
**Used when**:
- CONVERSATION_BACKEND=huggingface (required)
- Expression LLM (EXPRESS_LLM_MODE=instructor or hf)
- Notification classification/summarization

### GEMINI_API_KEY
**Format**: `AIza...`  
**Description**: Google Gemini API key  
**Used when**: CONVERSATION_BACKEND=gemini

---

## Expression LLM (Ambient Motion)

### EXPRESS_LLM_MODE
**Values**: `noop` (default), `instructor`, `hf`  
**Description**: Which LLM backend to use for ambient expression  
**Details**:
- `noop`: No ambient expressions (safe default)
- `instructor`: Structured output via instructor + HF router (recommended)
- `hf`: Legacy HuggingFace InferenceClient (less reliable)

### EXPRESS_HF_MODEL
**Format**: Model ID string  
**Example**: `google/gemma-4-26B-A4B-it`  
**Default**: `google/gemma-4-26B-A4B-it` (from curated catalog)  
**Description**: Overrides the default expression LLM model

### EXPRESS_T_QUIET
**Format**: Float (seconds)  
**Default**: `1.5`  
**Description**: Minimum seconds after explicit desire before ambient expression

### EXPRESS_T_THROTTLE
**Format**: Float (seconds)  
**Default**: `2.0`  
**Description**: Minimum seconds between ambient expression LLM calls

### EXPRESS_MAX_QUEUE_DEPTH
**Format**: Integer  
**Default**: `3`  
**Description**: Max queued desires before expression LLM pauses (backpressure)

---

## LLM Router and Models

### HF_ROUTER_BASE_URL
**Format**: URL  
**Default**: `https://router.huggingface.co/v1`  
**Description**: HuggingFace Inference Providers router endpoint

### MODEL_NAME
**Format**: Model ID string  
**Example**: `meta-llama/Llama-3.3-70B-Instruct`  
**Description**: Overrides persisted model selection for conversation LLM

### REACHY_EXPRESS_LLM_MODEL
**Format**: Model ID string  
**Description**: Model for notification classification (when using OPENAI_BASE_URL)

---

## Credentials and Integrations

### HA_URL
**Format**: URL  
**Example**: `http://10.0.0.111:8123`  
**Description**: Home Assistant base URL for MCP bridge

### HA_TOKEN
**Format**: Long-lived access token  
**Example**: `eyJ0eXAiOiJKV1Q...`  
**Description**: Home Assistant bearer token for REST API calls

### VISION_LLM_URL
**Format**: URL  
**Example**: `http://10.0.0.30:11434/v1`  
**Description**: OpenAI-vision-compatible endpoint for guard deep-pass vision

### VISION_LLM_MODEL
**Format**: Model name  
**Example**: `llava`, `qwen2-vl`, `gpt-4o-mini`  
**Description**: Vision model name at VISION_LLM_URL endpoint

### VISION_LLM_KEY
**Format**: API key  
**Description**: Bearer token for VISION_LLM_URL (optional for local Ollama)

---

## File Paths and State

### REACHY_ENV_FILE
**Format**: Absolute path  
**Default**: `~/reachy-boot/.env` (fallback chain: workspace .env, etc.)  
**Description**: Location of credentials file loaded at startup

### REACHY_BATCH_SUMMARY_LLM_FILE
**Format**: Absolute path  
**Default**: `~/.local/state/reachy/batch-summary-llm`  
**Description**: Toggle file for LLM-based batch notification summarization

### REACHY_INTERPRET_MODE_FILE
**Format**: Absolute path  
**Default**: `~/.local/state/reachy/interpret-mode`  
**Description**: Toggle file for LLM-based notification brevity rephrasing

### REACHY_DESIRES_PATH
**Format**: Absolute path  
**Default**: `/tmp/reachy-desires.jsonl`  
**Description**: JSON-line queue file for motion desires (IPC between threads)

### REACHY_ANNOUNCE_MARKER_FILE
**Format**: Absolute path  
**Default**: `/tmp/reachy-announce-marker.json`  
**Description**: Activity chip marker for WebUI status updates

---

## WebUI and Auth

### REACHY_AUTH_TOKEN
**Format**: Shared secret string  
**Description**: Bearer token for WebUI authentication (required for non-localhost)

### REACHY_AUTH_MODE
**Values**: `enforce` (default), `warn`, `off`  
**Description**: Authentication enforcement level  
**Notes**: `warn` logs but allows (migration only); `off` disables auth

---

## Testing and Development

### AUTOLOAD_EXTERNAL_TOOLS
**Values**: `0`, `1`  
**Default**: `0`  
**Description**: Auto-load tools from REACHY_MINI_EXTERNAL_TOOLS_DIRECTORY

### REACHY_MINI_EXTERNAL_TOOLS_DIRECTORY
**Format**: Absolute path  
**Description**: Directory containing external tool Python modules

---

## Wake Words

### WAKE_WORD_LIBRARY
**Values**: Path to wake word model directory  
**Description**: Location of openWakeWord model files

---

## Notes

1. **Credential Priority**: Environment variables take precedence over file-based credentials
2. **Redaction**: All log output automatically redacts token-like patterns (sk-, hf-, etc.)
3. **Validation**: Invalid enum values fall back to safe defaults with warnings
4. **Testing**: Use `monkeypatch.setenv()` in tests rather than modifying live files
