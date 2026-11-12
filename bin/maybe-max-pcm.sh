#!/usr/bin/env bash
# M22.6: Set ALSA PCM playback volume to 100% at body-service start.
#
# WHY THIS EXISTS:
#   M22.6 was originally "done" via a manual `alsactl store` that baked
#   100% into the card state on this one Pi. A fresh Pi (or `alsactl
#   --reset`) drops PCM back to ~62%, so notification/aphorism TTS is
#   barely audible. This helper restores 100% on every body-service
#   start so the behaviour is reproducible without hand-tweaking ALSA.
#
# OPT-OUT (safety — "ears blown off" on headphones):
#   Set REACHY_TTS_VOLUME_OPTOUT=1 (or true/yes/on, case-insensitive)
#   in the systemd unit environment to skip the amixer call. Anything
#   else (including unset / empty) → run amixer.
#
# FAILURE TOLERANCE:
#   Always exits 0 — amixer may be absent on dev/test boxes, the card
#   may not have a PCM control yet (race during ALSA bring-up), etc.
#   We don't want this to block body-service startup.
#
# WIRING:
#   Called from systemd/reachy-subconscious-body.service via
#       ExecStartPre=/home/pollen/reachy-subconscious-expression-app/bin/maybe-max-pcm.sh
#   The `ExecStartPre=` (no `-` prefix) is fine because we always
#   exit 0 ourselves.

set -u

optout="${REACHY_TTS_VOLUME_OPTOUT:-}"
case "${optout,,}" in
    1|true|yes|on)
        echo "[maybe-max-pcm] REACHY_TTS_VOLUME_OPTOUT=${optout} — skipping amixer."
        exit 0
        ;;
esac

if ! command -v amixer >/dev/null 2>&1; then
    echo "[maybe-max-pcm] amixer not found — skipping (exit 0)."
    exit 0
fi

# PCM is the playback control on this card (verified via `amixer scontrols`
# during the M22.x sweep). Don't hard-code 'Master' — it doesn't exist here.
# Touch both PCM indices — this card has PCM,0 and PCM,1; setting only
# the bare name left the heard path untouched when the other index was muted.
ok=0
if amixer -q sset PCM 100% 2>/dev/null; then
    echo "[maybe-max-pcm] PCM set to 100%."
    ok=1
fi
if amixer -q sset PCM,1 100% 2>/dev/null; then
    echo "[maybe-max-pcm] PCM,1 set to 100%."
    ok=1
fi
if [ "$ok" -eq 0 ]; then
    echo "[maybe-max-pcm] amixer sset PCM / PCM,1 failed — continuing anyway."
fi

exit 0
