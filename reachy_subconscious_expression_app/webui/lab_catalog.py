"""Static Lab catalog shared by the operator WebUI and hosted demo."""

# Catalog shown on /lab. status: lab | live-wired | graduated.
EXPERIMENTS = (
    {
        "slug": "deck",
        "demo_blurb": "Arrange controls and try simulated modes, volume and e-stop.",
        "title": "Deck",
        "chip": "operate",
        "status": "live-wired",
        "core_route": None,
        "graduates_as": "Candidate for a tile console beside Glance.",
        "blurb": (
            "Mission-control tiles instead of tabs. Drag to arrange your own "
            "console. Some controls POST to the robot (mode, volume, chat, "
            "wake, e-stop); torque / mute / patrol / duck are still simulated."
        ),
    },
    {
        "slug": "rhythm",
        "demo_blurb": "Edit a daily timeline and copy the proposed schedule as JSON.",
        "title": "Rhythm",
        "chip": "configure",
        "status": "graduated",
        "core_route": "/schedule",
        "graduates_as": "Topbar calendar + Modes rail + /schedule.",
        "blurb": (
            "The robot's day as one 24-hour timeline. Sleep / quiet / guard "
            "bands. Graduated: the operator editor is /schedule."
        ),
    },
    {
        "slug": "moodpad",
        "demo_blurb": "Explore moods, record waypoints and play the motion on the avatar.",
        "title": "Mood Pad",
        "chip": "express",
        "status": "live-wired",
        "core_route": None,
        "graduates_as": "Candidate for Puppet / Express compose-then-fire.",
        "blurb": (
            "Valence × arousal pad. Preview body language, then fire a real "
            "registry primitive on the robot."
        ),
    },
    {
        "slug": "copilot",
        "demo_blurb": "Draft configuration changes in plain language and apply them to a browser-local preview.",
        "title": "Copilot",
        "chip": "configure",
        "status": "live-wired",
        "core_route": None,
        "graduates_as": "Candidate for Settings: natural-language diffs.",
        "blurb": (
            "Configure by asking. Local intent matcher drafts change-cards; "
            "Apply writes the matching FAMILY endpoints."
        ),
    },
)
