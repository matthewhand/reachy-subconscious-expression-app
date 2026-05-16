"""Wake-word subsystem.

We ship 9 pretrained models in `models/` (8 wake-words + 1 stop-word),
two libraries (pymicro_wakeword + pyopen_wakeword) selected per model via
the `type` field in each model's `.json` config file.

For M7 v1 the API is shaped for use by the guardian thread in M8:
- WakeWordListener(model_name=...).start() spawns a background thread
  that reads PCM from sounddevice, feeds it through pymicro_features,
  and calls `on_detected(model_name, score)` when a wake-event fires.

Live mic verification requires speaking the wake word; deferred to M11
boot integration. M7 ships the loader + listener scaffold + unit tests.
"""
