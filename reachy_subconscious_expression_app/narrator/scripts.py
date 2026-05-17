"""Narrative scripts per milestone. Hand-curated, short, TTS-friendly.

Each entry: list of sentences progressing in depth. Sentence 0 is the
brief intro; later sentences add detail. Keep individual sentences under
~25 words so piper synthesis stays snappy.
"""

from __future__ import annotations


MILESTONE_SCRIPTS: dict[str, list[str]] = {
    "M1": [
        "Milestone one was the study phase.",
        "I read the source of jarvis, hello world, and the home assistant app.",
        "From them I borrowed the threading model and the embody schema, but wrote our own code to a higher quality bar.",
        "It is where the entire design started.",
    ],
    "M1.5": [
        "Milestone one point five was the motor smoke test.",
        "A small script that energized the motors, played an emotion, played a dance, and went to sleep.",
        "It proved the SDK could move the body end to end.",
        "Without that proof, every later milestone would have been speculation.",
    ],
    "M1.7": [
        "Milestone one point seven introduced motor safety.",
        "Two motor owners had clashed earlier and we had to power the robot off.",
        "It uses five layers: a file lock, a daemon probe, a heartbeat, a broker pattern, and systemd conflicts.",
        "Any one of them alone is enough to prevent a repeat.",
        "After May sixteenth this layer is load bearing.",
    ],
    "M1.8": [
        "Milestone one point eight is the motor position watchdog.",
        "A read only thread inside the subconscious polls joint positions every half second.",
        "If a play move is commanded but the joints do not move, it logs a silent fail.",
        "It is defense in depth for the day a motor or cable goes quiet.",
    ],
    "M2": [
        "Milestone two was the web user interface.",
        "A sidecar served by fast api on port eight zero eight two.",
        "Seven tabs cover overview, wake words, backends, voice, tools, prompts, and signals.",
        "We use htmx and alpine so there is no build step, and the whole thing stays under one thousand lines of javascript.",
    ],
    "M3": [
        "Milestone three locked the motion desire schema.",
        "It is a small pydantic model: intent, prosody, intensity, optional primitives.",
        "Every tool that wants motion constructs one of these and drops it in a queue.",
        "Extra fields are forbidden, so the contract stays tight.",
    ],
    "M4": [
        "Milestone four built the primitive registry.",
        "Twenty dances from the dance library, eighty one emotions from a hugging face dataset.",
        "The conscious thread never sees those names; it just emits intents.",
        "A rule table maps intent and prosody to a specific primitive.",
    ],
    "M5": [
        "Milestone five wired the conscious side without forking the conversation app.",
        "We made an external profile and six tools that fire and return immediately.",
        "Each tool enqueues a motion desire instead of touching motors directly.",
        "It is the broker pattern that keeps the subconscious the only motor owner.",
    ],
    "M6": [
        "Milestone six is the subconscious service itself.",
        "It owns the reachy mini handle, drains the desires queue, and plays the resolved primitive.",
        "It runs inside the motor lock context so nothing else can fight it.",
        "Every transition is logged, every motor command tagged.",
    ],
    "M6.5": [
        "Milestone six point five is auto sleep on idle.",
        "After fifteen seconds with an empty queue the motors disengage.",
        "Saves power, saves wear, and stops the robot from staring at you blankly.",
        "On the next desire it re energizes and processes the work.",
        "You hear a small piper voice say going to rest when it fires.",
    ],
    "M7": [
        "Milestone seven was wake word integration.",
        "Nine bundled models, two libraries, pymicro and pyopen.",
        "The listener thread feeds microphone audio through pymicro features into the detector.",
        "Default wake word is okay nabu. Live mic test is deferred to boot integration.",
    ],
    "M8": [
        "Milestone eight is the guardian orchestrator.",
        "It is the sleep wake lifecycle manager that owns conscious and subconscious threads.",
        "An inactivity watchdog can put the system to sleep after five minutes.",
        "Web posts to slash sleep or slash wake reach the guardian through a file based bridge.",
    ],
    "M9": [
        "Milestone nine added the gated expression language model.",
        "It only runs while the robot is speaking or thinking, never while idle.",
        "It reads recent chat history and emits motion plans as json.",
        "By default it is a no op; the hugging face backend is one flag away.",
    ],
    "M10": [
        "Milestone ten proved the model context protocol works as a side channel.",
        "A tiny stdio server exposes get state and enqueue intent as tools.",
        "External agents like claude desktop can drive the robot through it.",
        "It is the foundation for the home assistant integration milestone.",
    ],
    "M16": [
        "Milestone sixteen got a partial fix in wave five.",
        "All three subconscious systemd units now load credentials from the boot dot env file.",
        "Before, credentials saved through the web user interface only reached subprocesses that explicitly parsed the dot env.",
        "In process consumers like the expression llm never saw them and silently ran without a token.",
        "Now the body, web user interface, and guardian services all import the file at start with environment file equals dash slash home slash pollen slash reachy boot slash dot env.",
        "The leading dash makes it safe on a fresh checkout when the file does not yet exist.",
        "A daemon reload is required for the change to take effect.",
    ],
    "M22": [
        "Milestone twenty two replaced espeak with piper.",
        "Both piper and supertonic were already installed in the venv.",
        "We wrote an engine abstraction that synthesizes to a wav file and plays through alsa.",
        "It does not need the motor lock, so it is always safe to speak.",
        "Espeak survives as the ultimate error fallback.",
    ],
    "M22.5": [
        "Milestone twenty two point five gave every notification a paired aphorism.",
        "The main message plays in one voice; a short philosophical line follows in a different voice.",
        "There are ten aphorisms in the curated library so far.",
        "A new philosophical companion every time a notification arrives.",
    ],
    "M22.6": [
        "Milestone twenty two point six set the speaker volume to one hundred percent.",
        "The alsa pcm channel was at sixty two percent before, which was just too quiet.",
        "A future revision will let you control volume from the web user interface.",
    ],
    "M22.5": [
        "Milestone twenty two point five chained an aphorism after every notification.",
        "The main message plays in one voice; a short philosophical line follows in a different voice.",
        "Ten curated aphorisms in the library so far, picked randomly per notification.",
        "Small philosophical company, every time the robot delivers news.",
    ],
    "M22.7": [
        "Milestone twenty two point seven gave text to speech a head start.",
        "Synthesis now runs in a thread pool the instant a desire is dequeued, in parallel with motion.",
        "A per voice exponential moving average tracks how long synth actually takes.",
        "When the estimate exceeds the motion duration and the motors are at rest, the wake up is delayed so synth catches up.",
        "Audio and gesture land together; the awkward silence after the motion is gone.",
    ],
    "M27": [
        "Milestone twenty seven is the reachy mood model.",
        "Twelve categories: calm, curious, joy, excited, playful, proud, love, sad, angry, fearful, bored, and shy.",
        "All twenty dances and all eighty one emotions are tagged into those categories.",
        "A three axis mood vector, valence, arousal, and engagement, scores the categories and picks a pool of fitting primitives.",
        "The live mood updates from chat events and idle time are still to come.",
    ],
    "M29": [
        "Milestone twenty nine adds OpenAPI to MCP bridges.",
        "Using matthewhand's mcp openapi proxy, any documented REST API becomes a set of MCP tools.",
        "We tested it against Home Assistant: twenty three endpoints parsed, six hundred and seventy nine entities reachable.",
        "A new web UI tab will let you register any spec URL plus a bearer token to spin up a bridge.",
        "Claude Desktop, our own MCP server, or any future agent can drive those tools.",
    ],
    "M29.1": [
        "Milestone twenty nine point one ships the MCP server registry.",
        "Thirteen preloaded server configs from the openapi proxy examples, all disabled by default.",
        "Toggle them on in the new MCP Bridges tab; each has a prompt fragment that augments the system prompt.",
        "Enabled fragments aggregate, blank line separated, into a single addendum visible live.",
        "Twenty two contract tests, test driven, all green.",
    ],
    "M30": [
        "Milestone thirty adds three home assistant tools to the conversation profile.",
        "Get states, call service, and render template. The LLM can read or control any HA entity.",
        "Test driven development: eighteen tests written before any tool code existed, all green.",
        "Live verified: twenty eight light entities detected, template render returns ten lights on, eight off.",
        "Auth uses the existing HA token from dot env. Tools never touch the motor lock.",
    ],
    "M1.8": [
        "Milestone one point eight is the read only motor position watchdog.",
        "A thread inside the subconscious polls joint positions twice a second.",
        "If a play move was just commanded but the joints did not change, it raises a silent fail warning.",
        "Defense in depth for the day a cable goes quiet or the daemon mis behaves.",
    ],
    "M6.5": [
        "Milestone six point five made the robot auto sleep when idle.",
        "After fifteen seconds with an empty queue the motors disengage.",
        "Saves power, saves wear, and stops the body from staring at you blankly.",
        "On the next desire it re energizes and processes the work, like nothing happened.",
        "You hear a small piper voice say going to rest when it fires.",
    ],
    "M36": [
        "Milestone thirty six surfaces the motor controller state in the web U I.",
        "The subconscious body service writes a small JSON file at three transitions: motor wake, primitive start, and completion.",
        "Atomic rewrites at slash tmp slash reachy motor state dot json — the U I never sees a torn read.",
        "The signals tab now shows the current primitive name, kind, duration, remaining time, queue depth, motors at rest, and a lifetime completed count.",
        "Layout headroom is reserved for a future three D model render right beside the numbers.",
    ],
    "M41": [
        "Milestone forty one lands the live three D Reachy Mini in the signals tab.",
        "It is a vanilla three dot j s render driven by an import map. No build step, no react, no node modules on the pi.",
        "Forty one s t l meshes and one U R D F file, about seventeen megabytes, come straight from the desktop app's apache two licensed assets.",
        "The motor watchdog publishes head and antenna positions every five hundred milliseconds to slash tmp slash reachy joint positions dot json.",
        "Signals snapshot reads them best effort. If the watchdog is off, the canvas just sits at the neutral pose.",
        "Lazy boot keeps the e two e screenshot capture happy. Web g l only spins up after the canvas scrolls into view plus a one and a half second beat.",
        "Verified head tuple width is seven: yaw body plus six stewart legs, exactly matching the desktop app's joint map.",
        "Deferred for now: passive joints, theming, idle camera tween. Leg rods will float at extreme head poses until we port the kinematics closure.",
    ],
    "M50.1": [
        "Milestone fifty point one is the ambient noise substrate.",
        "The wake word listener already keeps the microphone open all day. We piggy back on its audio callback to compute the root mean square of every frame, before the wake word features even run.",
        "Each five hundred milliseconds of audio collapses into one rolling slot. Six hundred slots cover five minutes, three thousand six hundred cover thirty minutes.",
        "A background thread atomically rewrites slash tmp slash reachy ambient noise dot json every five seconds, with the latest reading, both rolling averages, a classification band from silent to very loud, and a suppressed flag.",
        "When the conversation app is alive, the microphone belongs to it. We set suppressed true and stop publishing readings, so the auto quiet controller and the signals meter know to wait.",
        "Three environment variables let you change the file path, the publish cadence, and the four threshold cut points.",
        "Zero new microphone contention. Twenty four contract tests pin the math, the rolling windows, atomicity, and every suppression branch. Consumers: milestone fifty point two for auto quiet, fifty point three for the signals meter, and forty seven for per utterance wait for silence.",
    ],
    "M14.1": [
        "Milestone fourteen point one wires the skill registry into the LLM tool surface.",
        "Two new tools land in the conversation profile: list skills and invoke skill.",
        "List skills returns name and description for every loaded markdown skill.",
        "Invoke skill returns the full markdown body so the language model can read and follow it inline.",
        "Skills are prompts, not code. They live as markdown files with YAML frontmatter, the same shape as Claude Code skills.",
        "Ten contract tests cover metadata, the two bundled examples, the unknown name hint, and the tools dot t x t wiring.",
    ],
    "M20.6": [
        "Milestone twenty point six closes the last mile from notification to motion.",
        "Before this, notifications landed on a queue and nothing pulled them. The motors never knew.",
        "A small drainer now runs once per subconscious tick. It pulls at most one notification, classifies it, and turns it into a motion desire on the main queue.",
        "Four safeguards keep it gentle: the motor lock from milestone one point seven guarantees only one drainer process, the rate cap is one per tick, identical messages within sixty seconds coalesce, and a deep desires queue causes the tick to skip.",
        "Critical notifications fire a loud, non-interruptible utterance. Low and medium fire a silent emotion primitive and a pre-prompt the next conversation reads.",
        "Twelve contract tests pin every safeguard. Physical activation needs a service restart.",
    ],
    "M20.7": [
        "Milestone twenty point seven gives callers two new levers on how a notification is played.",
        "First, a voice field on the request lets you pick which piper voice the content announcement uses. The catalog covers eight curated voices: Lessac, Ryan, Amy, Alan, and Jenny, in low and medium quality. Unknown ids log a warning and fall back to the engine default.",
        "Second, remote notifications now get a two step delivery. A brief espeak intro line, "
        "message from X, plays first, in the robotic voice. Then the piper content follows in your chosen voice.",
        "Intro is automatic for remote sources like Home Assistant, Hermes agents, and m c p bridges. It is off for internal sources like the narrator or ambient reactions. You can force it on or off, and you can override the intro line verbatim.",
        "The rate cap still counts at the notification layer, not the desire layer. One notification with intro on still equals one rate cap unit.",
        "Ten new contract tests bring the drainer suite from twelve to twenty two and the full app suite from six hundred sixty five to six hundred seventy five.",
    ],
    "M20.8": [
        "Milestone twenty point eight teaches the robot to batch non urgent notifications instead of interrupting every few seconds.",
        "When quiet mode is on, low, medium, and high urgency notifications are skipped at the drainer. They stay in the queue. Critical urgency, like a smoke alarm or a water leak, always bypasses quiet mode. That is a safety property.",
        "When the quiet window expires, the drainer collects everything that piled up. If two or more notifications are waiting, it builds a single summary announcement. You have N notifications: from this source, that message; from that source, the other message. Up to five named items, then a tail clause for the rest.",
        "After the summary plays, all batched items are marked delivered and acknowledged, and a fresh thirty minute window opens. The rhythm becomes a skim every half hour instead of a constant trickle.",
        "State lives in a single file at slash tmp slash reachy quiet until, holding the expiry epoch. Three new HTTP routes let you toggle it. The Signals tab gains a one click button with a live countdown.",
        "Eight new contract tests bring the drainer suite from twenty two to thirty and the full app suite from six hundred seventy five to six hundred eighty three.",
    ],
    "M20.9": [
        "Milestone twenty point nine makes the batched summary sound like a person, not a robot reading a list.",
        "When the quiet window expires with two or more queued items, the drainer used to concatenate a rule based string. You have three notifications, from this source colon, from that source colon, and so on.",
        "Now the same backlog is fed to the expression language model, gemma four twenty six B A four B instruct, in instructor tools mode. It returns one natural sentence the text to speech speaks. For example: while you were heads down, the front door opened, your milk delivery is on its way, and a package went out for delivery.",
        "If the language model fails, no token, network error, validation problem, the drainer silently falls back to the rule based string and logs a warning. There is never silence.",
        "The toggle is on by default. State lives in a single file at slash tmp slash reachy batch summary llm, holding a one or a zero. Three new HTTP routes let you flip it. The Signals tab gains a second one click toggle right under the quiet mode panel.",
        "Eight new drainer tests plus three new web UI route tests bring the full app suite from six hundred eighty three to six hundred ninety four.",
    ],
    "M20.10": [
        "Milestone twenty point ten gives notifications a pre announce wind up gesture, a notification of the notification.",
        "Before this, every espeak intro played the same calm head tilt, thoughtful one. Now the intro primitive is sender shaped. A Home Assistant event gets curious. An agent message gets attentive. A weather or news feed gets thoughtful. Unknown senders fall back to attentive.",
        "A note on safety: serious one is not in the live emotions library, so the system source falls back to attentive instead of crashing the drainer with a missing primitive.",
        "A new file backed toggle at slash tmp slash reachy intro pool mode lets you switch between three modes. Fixed always uses thoughtful one. By source is the new default, sender shaped. Random pool picks uniformly from the deduplicated union of all attention primitives.",
        "Three new HTTP routes let the web UI set the mode. The Signals tab gains a three button toggle with a current mode indicator.",
        "Eight new drainer tests plus four new web UI route tests pin the contract.",
    ],
    "M20.11": [
        "Milestone twenty point eleven matches the body language to the message, not just to the act of announcing.",
        "Before this, every notification's content gesture was the same. A loud high arousal pool, regardless of meaning. Your dishwasher finished and the smoke alarm both fired the same primitive.",
        "Now the classifier attaches a mood category alongside intent. The expression language model is asked to pick one of twelve categories: calm, curious, joy, excited, playful, proud, love, sad, angry, fearful, bored, shy. The rule based fallback derives one from intent. Alert maps to fearful. Inform maps to curious. Celebrate maps to joy. Status maps to calm.",
        "The drainer then routes the content primitive through pool for mood category, validated against the live registry. Your dishwasher finished plays a cheerful gesture. The smoke alarm plays an anxious one.",
        "The batched summary path from milestone twenty point nine also gets a content typed gesture, picked by the batch's dominant urgency. A backlog of low urgency notifications gestures calmly. A mix that includes a critical gestures fearfully.",
        "Fifteen new drainer tests pin the mapping for every intent, every category, and every dominant urgency case.",
    ],
    "M21": [
        "Milestone twenty one fixes two production bugs in the notification importance and acknowledgment lifecycle.",
        "Bug one. A high urgency notification from one of the agents re played every sixty seconds for thirty plus minutes until the user manually acknowledged it. The root cause was that peek due for announce kept re surfacing the unacknowledged item indefinitely, and the sixty second coalesce window only gated the inter fire interval, it never stopped it.",
        "The fix caps re fires at three plays by default, controllable via the environment variable reachy max reannounce. After the cap is hit, the notification flips a burned in flag, peek due for announce filters it out, and the row stays pending and acknowledgeable. The re fire intervals now follow an exponential backoff schedule: sixty seconds, then one hundred eighty, then five hundred forty, ratio three.",
        "Bug two. The dedupe layer was brittle. Case sensitive on source. Whitespace sensitive on message. No persistence across subconscious restarts. No content hash defense across sources. And ten log lines per second per coalesced item.",
        "The fix normalizes the coalesce key by case folding the source and stripping whitespace from both sides of the message. State is persisted to a file at slash tmp slash reachy coalesce state json, so a flood pre restart does not restart fresh. A parallel content hash map gives cross source observability: two sensors firing the same news within five minutes get a warning log, but never block. Coalesce skip logs are throttled to the first plus every tenth, hundredth, thousandth inside a ten second window, with the cumulative count carried in the line so nothing is silently swallowed.",
        "Two new endpoints land. POST slash notify slash snooze slash id hides one notification for an hour by default. POST slash notify slash snooze all silences every pending notification for thirty minutes. Both file backed at slash tmp slash reachy notify snooze json with automatic expiry.",
        "Ten new contract tests cover the cap, the backoff schedule, key normalization, persistent state across a simulated restart, content hash observability, log throttling, and both snooze endpoints. The full suite stays green at eight hundred eighty six.",
    ],
    "M50.2": [
        "Milestone fifty point two teaches the robot to quiet itself when the room is sustained loud, no human toggle required.",
        "A new daemon thread inside the subconscious body wakes every thirty seconds, reads the ambient noise file that milestone fifty point one publishes, and checks one rule: if the five minute rolling RMS average has stayed above the loud threshold for at least five minutes, and the user has not manually toggled quiet mode in the last hour, auto activate quiet mode for thirty minutes.",
        "The behaviour is intentionally asymmetric. A noisy room means the robot adapts. A silent room means the user is in charge. The controller never auto deactivates quiet mode, and never shortens an existing longer quiet window.",
        "Manual versus auto activations are distinguished by a tiny source tracker file at slash tmp slash reachy quiet source json. The web UI post and delete handlers stamp the source as manual; the controller stamps the source as ambient noise auto. The web UI can now show, on the signals tab, whether the active quiet window was user toggled or noise driven.",
        "Five environment variables tune the behaviour. Reachy auto quiet on noise turns it off entirely. Reachy auto quiet sustained s controls the sustained duration, default three hundred. Reachy auto quiet cooldown s controls the manual cooldown, default thirty six hundred. Reachy auto quiet window s controls the auto activation length, default eighteen hundred. Reachy ambient noise file overrides the input path.",
        "Thirteen new contract tests pin every decision branch: disabled, sustained, not sustained, manual cooldown, expired cooldown, stale ambient file, missing ambient file, won't shorten longer window, source file shape, below threshold streak reset, and the manual post and delete hooks. Plus a thread plumbing smoke test.",
    ],
    "M50.3": [
        "Milestone fifty point three brings the room loudness sensor into the signals tab.",
        "Before this, the milestone fifty point one ambient noise publisher was writing a small json file every five seconds, and nobody was looking at it. The milestone fifty point two auto quiet controller was the only reader.",
        "Now the milestone forty nine point four slash state aggregator gains two new sub blocks. Ambient noise mirrors the publisher's snapshot directly. Auto quiet history surfaces the last ten times the controller flipped quiet mode on because the room got loud.",
        "The signals tab renders a colour coded classification badge: silent gray, quiet green, normal blue, loud orange, very loud red. A horizontal r m s bar shows the current sample with the four threshold tick marks marked. A small sparkline tracks the last five minutes of polls.",
        "When the conversation app holds the microphone, the panel reports muted, conv active, instead of showing stale numbers. That tells the operator the sensor is working but suspended on purpose.",
        "Failure isolation per the milestone forty nine point four pattern: missing files yield null or empty list, never a five hundred. The aggregator stays green even when the sensor is not running yet.",
        "Six new contract tests cover the shape, the suppressed surfacing, the missing file fallbacks, the history tail of ten entries, and malformed line skipping. One new web user interface test pins the panel headings and Alpine bindings.",
    ],
    "M49.5": [
        "Milestone forty nine point five exposes the primitive catalog over HTTP, so external clients can pick names that actually exist.",
        "Before this, twenty dances, eighty one emotion primitives, and twelve mood categories, the project's actual content vocabulary, were not addressable over HTTP. The only way to discover valid primitive names was to read source or scrape the web user interface HTML.",
        "Now a single GET to slash primitives returns counts, the twelve mood categories in M four order, every dance, and every emotion. Each entry carries name, description, and primary mood category.",
        "A bonus endpoint, GET slash primitives slash by mood slash category, returns the subset tagged for a given mood. Unknown categories get a four oh four with the list of valid names embedded in the error so the client can self correct.",
        "Twenty three new contract tests cover counts, shape, sorting, the M four spec match, the four oh four envelope, and every documented category.",
    ],
}


def script_for(milestone_id: str) -> list[str]:
    """Return the narrative for a milestone, or a generic placeholder."""
    if milestone_id in MILESTONE_SCRIPTS:
        return MILESTONE_SCRIPTS[milestone_id]
    return [
        f"Milestone {milestone_id.replace('M', '').replace('.', ' point ')} is in progress.",
        "I have not yet written a detailed narrative for it.",
        "Check back later for more.",
    ]
