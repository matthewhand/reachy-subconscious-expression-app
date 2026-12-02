# Restricted artifact classification — issue #239

Any artifact in the recovery set that matches a category below **must never be
uploaded to a source repository** (GitHub, package registries, container images,
log sinks). It may only live in the approved encrypted off-host destination from
the [outage preservation runbook](OUTAGE_PRESERVATION_RUNBOOK_239.md).

The classifier `reachy_subconscious_expression_app/scripts/restricted_scan.py`
enforces this by name/path pattern and exits 1 (fail closed) on any hit.

| Category | Patterns (case-insensitive) | Examples |
|----------|-----------------------------|----------|
| credentials | `*credential*`, `*secret*`, `*.pem`, `*.key`, `*.p12`, `*token*` | `credentials.json`, `server.key`, `hf_token` |
| env | `.env`, `*.env`, `*.env.*`, `*env.example*` | `.env`, `robot.env`, `.env.production` |
| logs | `*.log`, `*.jsonl`, `*transcript*` | `guardian.log`, `conv.jsonl`, `transcript.txt` |
| source_backup | `*.bundle`, `*dirty-files*`, `*all-refs*` | `app-git-all-refs.bundle`, `boot-dirty-files.tar.gz` |
| weights | `*.pt`, `*.onnx`, `*.tflite`, `*.safetensors`, `*.ckpt`, `*.h5` | `yolov8n-pose.pt`, `model.onnx` |
| audio | `*.wav`, `*.mp3`, `*.flac`, `*.m4a`, `*.ogg`, `*.opus` | `clip.wav`, `greeting.mp3` |
| images | `*.jpg`, `*.jpeg`, `*.png`, `*.gif`, `*.bmp`, `*.heic`, `*.webp` | `frame.jpg`, `capture.png` |

## Rule

- One restricted hit ⇒ do **not** upload; keep it in the encrypted off-host
  destination only.
- The original non-Git Pipecat terse directory is known to contain environment
  files, logs and historical source backups — treat the whole directory as
  restricted until classified clean.
- When in doubt, classify as restricted. The classifier is a floor, not a
  guarantee; a human review of the real artifacts is still required (owner-gated).

## Offline use

~~~bash
python3 -m reachy_subconscious_expression_app.scripts.restricted_scan \
    --manifest /path/to/manifest.json
# or walk a directory read-only:
python3 -m reachy_subconscious_expression_app.scripts.restricted_scan \
    --scan /path/to/dir
~~~

Exit 0 = clean, 1 = restricted artifacts present, 2 = usage error.