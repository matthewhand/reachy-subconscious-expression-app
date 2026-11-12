# Glance mode history

Open **Last 24 hours** in Glance to see operating modes, the observed
Sleep (quiet) lock, applied night-volume caps, and wake detections. The
current quiet schedule and cap come from the guardian host's night-volume
configuration. The chart uses local time labels and leaves unobserved
periods blank. It starts collecting after deployment.

The history records changes and wake detections as they happen. Wake-word
ticks include detections that were blocked by Sleep lock, so compare the
wake lane with the operating-mode lane. Wave and sustained-noise ticks
mark accepted triggers. The volume lane shows successful night-volume
scheduler changes. It does not establish the instantaneous speaker
level during a conversation or while muted.

The family-authorized GET /events/modes endpoint returns a window up to
24 hours. It may return the last known mode or policy before that window
as an anchor. The atomic ledger retains up to 48 hours and 2,048 events.
The browser loads it when opened and refreshes once per minute while
visible. Demo mode does not read the live history.

Off-robot acceptance uses synthetic guardian state and Chromium. Before
sign-off, check a real phone and desktop and compare motors-off Statue
idle CPU against the prior revision.
