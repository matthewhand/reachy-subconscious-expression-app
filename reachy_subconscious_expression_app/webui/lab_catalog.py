"""Static Lab catalog shared by the operator WebUI and hosted demo."""

# Catalog shown on /lab. status: lab | live-wired | graduated.
EXPERIMENTS = (
    {
        "slug": "deck",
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
