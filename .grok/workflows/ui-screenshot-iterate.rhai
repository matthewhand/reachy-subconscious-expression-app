// ui-screenshot-iterate — high fan-out WebUI quality loop
// inspect screenshots (multi-lens) → adversarial verify → TDD fixes → skeptic sweep
// Re-runnable: each launch is one iteration; re-invoke after recapture for another pass.
let meta = #{
    name: "ui-screenshot-iterate",
    description: "Multi-perspective screenshot interrogation, TDD fixes, and skeptical completion review for the Reachy WebUI",
    when_to_use: "When you have compute budget and want a full screenshot→defect→fix→skeptic iteration on the operator WebUI",
    phases: [
        #{ title: "Recapture", detail: "optional fresh PNGs from live WebUI" },
        #{ title: "Inventory", detail: "map screenshots to templates/routes" },
        #{ title: "Inspect", detail: "multi-lens fan-out per page" },
        #{ title: "Verify", detail: "adversarial evidence per finding" },
        #{ title: "Plan", detail: "prioritize TDD work list" },
        #{ title: "Implement", detail: "tests-first fixes for top items" },
        #{ title: "Skeptic", detail: "completion / residual review" },
        #{ title: "Report", detail: "write iteration report" },
    ],
};

// ---- schemas ----
let inventory_schema = #{
    "type": "object",
    "required": ["pages", "notes"],
    "properties": #{
        "pages": #{
            "type": "array",
            "maxItems": 40,
            "items": #{
                "type": "object",
                "required": ["page", "screenshot", "template", "route"],
                "properties": #{
                    "page": #{ "type": "string" },
                    "screenshot": #{ "type": "string" },
                    "template": #{ "type": "string" },
                    "route": #{ "type": "string" },
                    "stale_risk": #{ "type": "string" },
                },
            },
        },
        "notes": #{ "type": "string" },
    },
};

let findings_schema = #{
    "type": "object",
    "required": ["findings"],
    "properties": #{
        "findings": #{
            "type": "array",
            "maxItems": 6,
            "items": #{
                "type": "object",
                "required": ["id", "page", "lens", "severity", "title", "issue", "evidence"],
                "properties": #{
                    "id": #{ "type": "string" },
                    "page": #{ "type": "string" },
                    "lens": #{ "type": "string" },
                    "severity": #{ "type": "string" },
                    "title": #{ "type": "string" },
                    "issue": #{ "type": "string" },
                    "evidence": #{ "type": "string" },
                    "code_paths": #{ "type": "string" },
                    "suggested_test": #{ "type": "string" },
                    "suggested_fix": #{ "type": "string" },
                },
            },
        },
    },
};

let verdict_schema = #{
    "type": "object",
    "required": ["real", "severity", "reason", "evidence", "code_paths", "suggested_test"],
    "properties": #{
        "real": #{ "type": "boolean" },
        "severity": #{ "type": "string" },
        "reason": #{ "type": "string" },
        "evidence": #{ "type": "string" },
        "code_paths": #{ "type": "string" },
        "suggested_test": #{ "type": "string" },
        "suggested_fix": #{ "type": "string" },
        "duplicate_of": #{ "type": "string" },
    },
};

let plan_schema = #{
    "type": "object",
    "required": ["work_items", "deferred", "summary"],
    "properties": #{
        "summary": #{ "type": "string" },
        "work_items": #{
            "type": "array",
            "maxItems": 16,
            "items": #{
                "type": "object",
                "required": ["id", "title", "severity", "page", "test_plan", "fix_plan", "files"],
                "properties": #{
                    "id": #{ "type": "string" },
                    "title": #{ "type": "string" },
                    "severity": #{ "type": "string" },
                    "page": #{ "type": "string" },
                    "test_plan": #{ "type": "string" },
                    "fix_plan": #{ "type": "string" },
                    "files": #{ "type": "string" },
                    "rationale": #{ "type": "string" },
                },
            },
        },
        "deferred": #{
            "type": "array",
            "maxItems": 24,
            "items": #{
                "type": "object",
                "required": ["id", "title", "why"],
                "properties": #{
                    "id": #{ "type": "string" },
                    "title": #{ "type": "string" },
                    "why": #{ "type": "string" },
                },
            },
        },
    },
};

let implement_schema = #{
    "type": "object",
    "required": ["id", "status", "summary", "tests_run", "files_changed"],
    "properties": #{
        "id": #{ "type": "string" },
        "status": #{ "type": "string" },
        "summary": #{ "type": "string" },
        "tests_run": #{ "type": "string" },
        "files_changed": #{ "type": "string" },
        "blocked_reason": #{ "type": "string" },
    },
};

let skeptic_schema = #{
    "type": "object",
    "required": ["dimension", "verdict", "residuals", "blockers"],
    "properties": #{
        "dimension": #{ "type": "string" },
        "verdict": #{ "type": "string" },
        "residuals": #{
            "type": "array",
            "maxItems": 12,
            "items": #{
                "type": "object",
                "required": ["title", "severity", "evidence"],
                "properties": #{
                    "title": #{ "type": "string" },
                    "severity": #{ "type": "string" },
                    "evidence": #{ "type": "string" },
                    "suggested_next": #{ "type": "string" },
                },
            },
        },
        "blockers": #{ "type": "array", "maxItems": 8, "items": #{ "type": "string" } },
        "notes": #{ "type": "string" },
    },
};

let recapture_schema = #{
    "type": "object",
    "required": ["ok", "summary", "paths"],
    "properties": #{
        "ok": #{ "type": "boolean" },
        "summary": #{ "type": "string" },
        "paths": #{ "type": "array", "maxItems": 40, "items": #{ "type": "string" } },
    },
};

// ---- args ----
let screenshot_dir = "/home/pollen/reachy-boot/screenshots";
let repo = "/home/pollen/reachy-subconscious-expression-app";
let max_fixes = 8;
let max_verify = 28;
let do_implement = true;
let do_recapture = true;

if args != () {
    if args.screenshot_dir != () { screenshot_dir = args.screenshot_dir; }
    if args.repo != () { repo = args.repo; }
    if args.max_fixes != () { max_fixes = args.max_fixes; }
    if args.max_verify != () { max_verify = args.max_verify; }
    if args.implement != () { do_implement = args.implement; }
    if args.recapture != () { do_recapture = args.recapture; }
}

// Canonical operator pages (current IA). Screenshots may also include legacy names.
let default_pages = [
    "glance", "settings", "signals",
    "backends", "voice", "prompts",
    "personas", "wake_words", "credentials",
    "tools", "skills", "agents", "mcp_bridges", "integrations",
    "express", "animation_audio",
];

let pages = default_pages;
if args != () && args.pages != () {
    pages = args.pages;
}

let lenses = [
    "operator-safety-honesty",
    "visual-layout-density",
    "copy-ia-hierarchy",
    "mobile-a11y-touch",
    "code-template-parity",
];

fn trimmed(s) {
    if type_of(s) == "string" {
        s.trim();
        s
    } else {
        ""
    }
}

fn severity_rank(s) {
    let t = trimmed(s);
    if t == "P0" { return 0; }
    if t == "P1" { return 1; }
    if t == "P2" { return 2; }
    if t == "P3" { return 3; }
    9
}

// ============================================================
// Phase: Recapture (optional — screenshots on disk may be stale)
// ============================================================
phase("Recapture");
let recapture_ok = false;
if do_recapture {
    log("Recapture requested — regenerating screenshots from live WebUI if possible");
    let rprompt = "";
    rprompt += "You are the screenshot recapture agent for the Reachy subconscious WebUI.\n";
    rprompt += "REPO: " + repo + "\n";
    rprompt += "OUTPUT DIR: " + screenshot_dir + "\n";
    rprompt += "LIVE UI is often at http://127.0.0.1:8082 (systemd unit reachy-subconscious-webui).\n\n";
    rprompt += "GOAL: Produce fresh full-page PNGs for every operator page.\n\n";
    rprompt += "STEPS (use tools; do not invent results):\n";
    rprompt += "1) cd to REPO. Check playwright/chromium availability.\n";
    rprompt += "2) Prefer: REACHY_CAPTURE_SCREENSHOTS=1 REACHY_SCREENSHOTS_DIR=" + screenshot_dir;
    rprompt += " python -m pytest tests/e2e/test_capture_screenshots.py -q --tb=line\n";
    rprompt += "   That suite uses the test live_server fixture — it does NOT need the systemd port.\n";
    rprompt += "3) If pytest path fails, try Playwright one-liners against http://127.0.0.1:8082 for each page:\n";
    rprompt += "   glance, settings, signals, backends, voice, prompts, personas, wake_words, credentials,\n";
    rprompt += "   tools, skills, agents, mcp_bridges, integrations, express (if routed), animation_audio if present.\n";
    rprompt += "4) List written PNG absolute paths with ls -la.\n";
    rprompt += "5) Return ok=true only if at least glance.png and settings.png exist and are >5KB.\n";
    rprompt += "If blocked (no browser), set ok=false and summarize; do not crash.\n";
    let rr = agent(rprompt, #{
        label: "recapture",
        capability_mode: "all",
        output_schema: recapture_schema,
    });
    if rr != () && rr.success && rr.output.ok == true {
        recapture_ok = true;
        log("Recapture OK: " + trimmed(rr.output.summary));
    } else {
        let why = "recapture failed or skipped";
        if rr != () && rr.success && rr.output.summary != () {
            why = trimmed(rr.output.summary);
        }
        log("Recapture not green — continuing with existing PNGs. " + why);
    }
} else {
    log("Recapture skipped (args.recapture=false)");
}

// ============================================================
// Phase: Inventory
// ============================================================
phase("Inventory");
let inv_prompt = "";
inv_prompt += "Inventory WebUI screenshots and map them to current code.\n";
inv_prompt += "SCREENSHOT_DIR: " + screenshot_dir + "\n";
inv_prompt += "REPO: " + repo + "\n";
inv_prompt += "EXPECTED PAGES (prefer these names): " + json_encode(pages) + "\n\n";
inv_prompt += "You MUST use tools:\n";
inv_prompt += "1) list_dir / shell ls on SCREENSHOT_DIR — record every .png\n";
inv_prompt += "2) Read REPO reachy_subconscious_expression_app/webui templates and router/nav\n";
inv_prompt += "   (templates/*.html, server.py or routers for routes). Map page slug → template path → route.\n";
inv_prompt += "3) Note missing screenshots for expected pages and legacy PNGs (overview, motors, diary, guard, express).\n";
inv_prompt += "4) Flag stale_risk if PNG mtime is clearly old vs current templates (if you can stat).\n";
inv_prompt += "5) Read 1-2 screenshots with read_file to confirm they are real UI captures.\n\n";
inv_prompt += "Return pages[] with page, screenshot (abs path), template, route, stale_risk.\n";
inv_prompt += "notes: short inventory summary. Empty pages only if directory truly empty after listing.\n";

let inv = agent(inv_prompt, #{
    label: "inventory",
    capability_mode: "all",
    output_schema: inventory_schema,
});

let page_rows = [];
if inv != () && inv.success && inv.output.pages != () {
    for p in inv.output.pages {
        page_rows.push(p);
    }
}
if page_rows.len() == 0 {
    // Deterministic fallback: known pages with assumed PNG path (inspectors will still try read_file)
    log("Inventory empty/failed — using deterministic page list from args/defaults");
    for pg in pages {
        page_rows.push(#{
            page: pg,
            screenshot: screenshot_dir + "/" + pg + ".png",
            template: "reachy_subconscious_expression_app/webui/templates/" + pg + ".html",
            route: "/" + pg,
            stale_risk: "unknown",
        });
    }
}
log("Inventory pages: " + page_rows.len().to_string());

// ============================================================
// Phase: Inspect — multi-lens fan-out
// ============================================================
phase("Inspect");
let inspect_jobs = [];
for prow in page_rows {
    let pg = trimmed(prow.page);
    let shot = trimmed(prow.screenshot);
    let tmpl = trimmed(prow.template);
    let route = trimmed(prow.route);
    for lens in lenses {
        let ip = "";
        ip += "You are a specialized WebUI reviewer for Reachy subconscious operator dashboard.\n";
        ip += "LENS: " + lens + "\n";
        ip += "PAGE: " + pg + "\n";
        ip += "SCREENSHOT (read with read_file — it is an image): " + shot + "\n";
        ip += "TEMPLATE (approx): " + tmpl + "\n";
        ip += "ROUTE: " + route + "\n";
        ip += "REPO: " + repo + "\n\n";
        ip += "MANDATORY TOOL USE:\n";
        ip += "1) read_file the SCREENSHOT image first. Describe what you actually see.\n";
        ip += "2) If PNG missing, still review the template/JS for this page under REPO and note screenshot_missing.\n";
        ip += "3) read_file / grep related templates, static JS (glance_mode.js, robot_3d.js, etc.), and tests/webui for this page.\n";
        ip += "4) Cross-check UI claims vs code honesty (labels that lie, disabled controls that look active, WIP banners, mute-all, e-stop, mode pads).\n\n";
        ip += "LENS DEFINITIONS:\n";
        ip += "- operator-safety-honesty: false status, mute/e-stop/mode lies, dangerous defaults, missing feedback, token loss\n";
        ip += "- visual-layout-density: overflow, stacking, spacing, contrast, dead space, broken chrome\n";
        ip += "- copy-ia-hierarchy: confusing labels, wrong grouping, nav IA, settings vs live confusion\n";
        ip += "- mobile-a11y-touch: hit targets, sticky bars, keyboard, cloak/x-data alpine breakage risk\n";
        ip += "- code-template-parity: screenshot vs current template mismatch; dead UI; missing features in UI or code\n\n";
        ip += "PRODUCT CONTEXT: modes Sleep/Active/Guard/Puppet; dual audio; wake words; glance is home; Settings is multi-section.\n";
        ip += "Prefer defects fixable in webui templates/static/tests. Skip pure backend product roadmap unless UI lies about it.\n\n";
        ip += "Return at most 6 findings. severity must be P0|P1|P2|P3.\n";
        ip += "id format: " + pg + "-" + lens + "-N (N starts at 1).\n";
        ip += "evidence must cite what you SAW in the screenshot and/or exact code snippet paths.\n";
        ip += "Empty findings is valid ONLY after reading screenshot (or confirming missing) AND reading template.\n";
        inspect_jobs.push(#{
            prompt: ip,
            label: "insp:" + pg + ":" + lens,
            capability_mode: "all",
            output_schema: findings_schema,
        });
    }
}

log("Launching " + inspect_jobs.len().to_string() + " inspect agents (pages×lenses)");
let inspect_results = parallel(inspect_jobs);

let raw_findings = [];
for r in inspect_results {
    if r != () && r.success && r.output.findings != () {
        for f in r.output.findings {
            raw_findings.push(f);
        }
    }
}
log("Raw findings: " + raw_findings.len().to_string());

if raw_findings.len() == 0 {
    let empty_report = "# UI screenshot iterate — empty inspect\n\nNo findings returned from inspect panel.\n";
    empty_report += "recapture_ok=" + recapture_ok.to_string() + "\n";
    empty_report += "pages=" + page_rows.len().to_string() + "\n";
    empty_report += "Re-run with recapture=true or narrower pages after confirming screenshots exist.\n";
    let ep = write_scratch_file("report.md", empty_report);
    complete(#{
        summary: "No findings from inspect",
        path: ep,
        recapture_ok: recapture_ok,
        raw_findings: 0,
        confirmed: 0,
        fixed: 0,
    });
}

// Cap verify queue: prefer P0/P1 first by simple partition
let verify_queue = [];
for f in raw_findings {
    let sev = "";
    if f.severity != () { sev = trimmed(f.severity); }
    if sev == "P0" || sev == "P1" {
        if verify_queue.len() < max_verify {
            verify_queue.push(f);
        }
    }
}
for f in raw_findings {
    if verify_queue.len() >= max_verify { break; }
    let sev = "";
    if f.severity != () { sev = trimmed(f.severity); }
    if sev != "P0" && sev != "P1" {
        verify_queue.push(f);
    }
}
if raw_findings.len() > verify_queue.len() {
    log("Truncated verify queue to " + verify_queue.len().to_string() + " of " + raw_findings.len().to_string());
}

// ============================================================
// Phase: Verify — adversarial
// ============================================================
phase("Verify");
let vjobs = [];
let vi = 0;
for f in verify_queue {
    let fid = "";
    if f.id != () { fid = trimmed(f.id); } else { fid = "f" + vi.to_string(); }
    let fpage = "";
    if f.page != () { fpage = trimmed(f.page); }
    let ftitle = "";
    if f.title != () { ftitle = trimmed(f.title); }
    let fissue = "";
    if f.issue != () { fissue = trimmed(f.issue); }
    let fev = "";
    if f.evidence != () { fev = trimmed(f.evidence); }
    let fcode = "";
    if f.code_paths != () { fcode = trimmed(f.code_paths); }
    let shot = screenshot_dir + "/" + fpage + ".png";

    let vp = "";
    vp += "Adversarially VERIFY a UI review finding. Default real=false unless YOU find independent evidence.\n";
    vp += "REPO: " + repo + "\n";
    vp += "FINDING_ID: " + fid + "\n";
    vp += "PAGE: " + fpage + "\n";
    vp += "TITLE: " + ftitle + "\n";
    vp += "CLAIMED ISSUE: " + fissue + "\n";
    vp += "CLAIMED EVIDENCE: " + fev + "\n";
    vp += "CLAIMED CODE PATHS: " + fcode + "\n";
    vp += "SCREENSHOT: " + shot + "\n\n";
    vp += "MANDATORY:\n";
    vp += "1) Re-read the screenshot (read_file image) if it exists.\n";
    vp += "2) Open the template/static/tests yourself — do not trust the claim.\n";
    vp += "3) Reject speculative taste nits unless they are clear operator harm or honesty bugs.\n";
    vp += "4) Reject findings about intentional WIP banners that correctly disclose incomplete features.\n";
    vp += "5) Reject if only screenshot is stale vs fixed code (explain).\n";
    vp += "6) If real=true: set severity P0-P3, code_paths, suggested_test (concrete pytest idea under tests/webui/), suggested_fix.\n";
    vp += "7) evidence must quote what you personally inspected.\n";
    vjobs.push(#{
        prompt: vp,
        label: "verify:" + fid,
        capability_mode: "all",
        output_schema: verdict_schema,
    });
    vi += 1;
}

let verdicts = parallel(vjobs);
let confirmed = [];
let ci = 0;
for v in verdicts {
    let base = verify_queue[ci];
    if v != () && v.success && v.output.real == true
        && v.output.evidence != () && trimmed(v.output.evidence) != "" {
        let item = #{
            id: if base.id != () { trimmed(base.id) } else { "c" + ci.to_string() },
            page: if base.page != () { trimmed(base.page) } else { "" },
            lens: if base.lens != () { trimmed(base.lens) } else { "" },
            title: if base.title != () { trimmed(base.title) } else { trimmed(v.output.reason) },
            issue: if base.issue != () { trimmed(base.issue) } else { "" },
            severity: if v.output.severity != () { trimmed(v.output.severity) } else { "P2" },
            evidence: trimmed(v.output.evidence),
            code_paths: if v.output.code_paths != () { trimmed(v.output.code_paths) } else { "" },
            suggested_test: if v.output.suggested_test != () { trimmed(v.output.suggested_test) } else { "" },
            suggested_fix: if v.output.suggested_fix != () { trimmed(v.output.suggested_fix) } else { "" },
            reason: if v.output.reason != () { trimmed(v.output.reason) } else { "" },
        };
        confirmed.push(item);
    }
    ci += 1;
}
log("Confirmed after adversarial verify: " + confirmed.len().to_string() + "/" + verify_queue.len().to_string());

if confirmed.len() == 0 {
    let nrep = "# UI screenshot iterate — nothing confirmed\n\n";
    nrep += "Raw findings: " + raw_findings.len().to_string() + "\n";
    nrep += "Verified queue: " + verify_queue.len().to_string() + "\n";
    nrep += "Confirmed: 0 (skeptics rejected all or no evidence).\n";
    nrep += "recapture_ok=" + recapture_ok.to_string() + "\n";
    nrep += "\n## Next iteration\nRe-run after fresher captures, or pass pages filter to focus.\n";
    let np = write_scratch_file("report.md", nrep);
    complete(#{
        summary: "0 confirmed findings",
        path: np,
        recapture_ok: recapture_ok,
        raw_findings: raw_findings.len(),
        confirmed: 0,
        fixed: 0,
    });
}

// ============================================================
// Phase: Plan
// ============================================================
phase("Plan");
let plan_prompt = "";
plan_prompt += "Prioritize confirmed WebUI findings into a TDD work list.\n";
plan_prompt += "REPO: " + repo + "\n";
plan_prompt += "MAX_FIXES this iteration: " + max_fixes.to_string() + "\n";
plan_prompt += "CONFIRMED_JSON:\n" + json_encode(confirmed) + "\n\n";
plan_prompt += "Rules:\n";
plan_prompt += "1) Deduplicate near-identical issues; keep the clearest id.\n";
plan_prompt += "2) Order work_items by severity then operator impact (P0 safety/honesty first).\n";
plan_prompt += "3) At most " + max_fixes.to_string() + " work_items for THIS iteration.\n";
plan_prompt += "4) Each work_item needs concrete test_plan (pytest file + assertion idea) and fix_plan and files.\n";
plan_prompt += "5) Prefer tests under tests/webui/ following existing style (read a couple tests first).\n";
plan_prompt += "6) Defer pure aesthetics, huge redesigns, and live-robot-only items with why.\n";
plan_prompt += "7) Avoid overlapping file ownership across work_items when possible (different pages).\n";
plan_prompt += "Use tools to skim tests/webui and templates before finalizing.\n";

let plan_r = agent(plan_prompt, #{
    label: "plan",
    capability_mode: "all",
    output_schema: plan_schema,
});

let work_items = [];
let deferred = [];
let plan_summary = "";
if plan_r != () && plan_r.success {
    if plan_r.output.summary != () { plan_summary = trimmed(plan_r.output.summary); }
    if plan_r.output.work_items != () {
        for w in plan_r.output.work_items {
            if work_items.len() < max_fixes {
                work_items.push(w);
            }
        }
    }
    if plan_r.output.deferred != () {
        for d in plan_r.output.deferred { deferred.push(d); }
    }
}

// Fallback plan from confirmed if planner failed
if work_items.len() == 0 {
    log("Planner empty — falling back to top confirmed by severity order P0 then P1 then rest");
    for want in ["P0", "P1", "P2", "P3"] {
        for c in confirmed {
            if work_items.len() >= max_fixes { break; }
            if trimmed(c.severity) == want {
                work_items.push(#{
                    id: c.id,
                    title: c.title,
                    severity: c.severity,
                    page: c.page,
                    test_plan: c.suggested_test,
                    fix_plan: c.suggested_fix,
                    files: c.code_paths,
                    rationale: c.reason,
                });
            }
        }
    }
}
log("Work items: " + work_items.len().to_string() + "; deferred: " + deferred.len().to_string());

// ============================================================
// Phase: Implement (TDD) — parallel by work item (shared workspace; disjoint pages preferred)
// ============================================================
phase("Implement");
let implement_results = [];
if do_implement && work_items.len() > 0 {
    let ijobs = [];
    for w in work_items {
        let wid = if w.id != () { trimmed(w.id) } else { "work" };
        let wtitle = if w.title != () { trimmed(w.title) } else { "" };
        let wsev = if w.severity != () { trimmed(w.severity) } else { "P2" };
        let wpage = if w.page != () { trimmed(w.page) } else { "" };
        let wtest = if w.test_plan != () { trimmed(w.test_plan) } else { "" };
        let wfix = if w.fix_plan != () { trimmed(w.fix_plan) } else { "" };
        let wfiles = if w.files != () { trimmed(w.files) } else { "" };

        let fp = "";
        fp += "You are a TDD implementer for Reachy WebUI. ONE work item only. Ship a green test + fix.\n";
        fp += "REPO: " + repo + "\n";
        fp += "WORK_ID: " + wid + "\n";
        fp += "SEVERITY: " + wsev + "\n";
        fp += "PAGE: " + wpage + "\n";
        fp += "TITLE: " + wtitle + "\n";
        fp += "TEST_PLAN: " + wtest + "\n";
        fp += "FIX_PLAN: " + wfix + "\n";
        fp += "FILES_HINT: " + wfiles + "\n\n";
        fp += "PROTOCOL (mandatory):\n";
        fp += "1) Read surrounding code and an existing tests/webui test for style (fixtures, client, markers).\n";
        fp += "2) Write or extend a pytest that fails for the right reason BEFORE the fix (or assert current broken contract).\n";
        fp += "3) Implement the minimal fix in templates/static/python webui code.\n";
        fp += "4) Run the focused pytest; iterate until green. Prefer:\n";
        fp += "   cd " + repo + " && python -m pytest <testfile>::<test> -q --tb=short\n";
        fp += "5) Do NOT push git. Do NOT broaden into unrelated refactors.\n";
        fp += "6) Avoid editing the same base chrome as other agents if not required; prefer page-local files.\n";
        fp += "7) If blocked (missing hardware, flaky e2e only), status=blocked with reason — do not fake tests.\n";
        fp += "8) status must be one of: fixed | partial | blocked | already_fixed\n";
        fp += "Return files_changed as comma-separated paths; tests_run as the pytest command(s).\n";
        ijobs.push(#{
            prompt: fp,
            label: "fix:" + wid,
            capability_mode: "all",
            output_schema: implement_schema,
        });
    }
    log("Implement fan-out: " + ijobs.len().to_string() + " agents");
    let ires = parallel(ijobs);
    for r in ires {
        if r != () && r.success && r.output != () {
            implement_results.push(r.output);
        } else {
            implement_results.push(#{
                id: "unknown",
                status: "blocked",
                summary: "implement agent failed or returned unusable output",
                tests_run: "",
                files_changed: "",
                blocked_reason: "agent_failure",
            });
        }
    }
} else {
    log("Implement skipped (implement=false or no work items)");
}

let fixed_n = 0;
for ir in implement_results {
    if ir.status != () {
        let st = trimmed(ir.status);
        if st == "fixed" || st == "already_fixed" || st == "partial" {
            fixed_n += 1;
        }
    }
}

// ============================================================
// Phase: Skeptic completion review (multi-dimension fan-out)
// ============================================================
phase("Skeptic");
let diff_hint = "";
// Prefer reviewing working tree changes if any
let sk_dims = [
    "regression-and-tests",
    "operator-honesty-safety",
    "alpine-xdata-cloak-html",
    "uat-matrix-alignment",
];
let sjobs = [];
for dim in sk_dims {
    let sp = "";
    sp += "Skeptical completion review for a UI iteration. Dimension: " + dim + "\n";
    sp += "REPO: " + repo + "\n";
    sp += "SCREENSHOT_DIR: " + screenshot_dir + "\n";
    sp += "PLAN_SUMMARY: " + plan_summary + "\n";
    sp += "WORK_ITEMS: " + json_encode(work_items) + "\n";
    sp += "IMPLEMENT_RESULTS: " + json_encode(implement_results) + "\n\n";
    sp += "MANDATORY TOOL USE:\n";
    sp += "1) git -C REPO status && git -C REPO diff (and diff --stat)\n";
    sp += "2) Read changed files; spot-check related tests.\n";
    sp += "3) For honesty/safety: re-check mute-all, e-stop, mode labels, tokens, busy banners against code.\n";
    sp += "4) For alpine/html: grep x-data quotes, x-cloak, raw JS dumps, unclosed tags in touched templates.\n";
    sp += "5) For UAT: skim docs/UAT_PLAN.md and tests/webui/test_uat_operator_matrix.py for regressions vs claims.\n";
    sp += "6) For regression-and-tests: run a focused pytest subset if implement claimed fixes; report real output.\n\n";
    sp += "verdict: pass | pass_with_residuals | fail\n";
    sp += "List residuals with evidence. blockers for ship-stoppers only.\n";
    sp += "Be adversarial: default to finding gaps. Empty residuals only after real inspection.\n";
    sjobs.push(#{
        prompt: sp,
        label: "skeptic:" + dim,
        capability_mode: "all",
        output_schema: skeptic_schema,
    });
}
let sres = parallel(sjobs);
let skeptic_out = [];
for r in sres {
    if r != () && r.success && r.output != () {
        skeptic_out.push(r.output);
    }
}

// ============================================================
// Phase: Report
// ============================================================
phase("Report");
let report = "";
report += "# UI screenshot iterate — report\n\n";
report += "## Run config\n";
report += "- screenshot_dir: `" + screenshot_dir + "`\n";
report += "- repo: `" + repo + "`\n";
report += "- recapture_ok: " + recapture_ok.to_string() + "\n";
report += "- pages inventoried: " + page_rows.len().to_string() + "\n";
report += "- lenses: " + lenses.len().to_string() + "\n";
report += "- max_fixes: " + max_fixes.to_string() + "\n";
report += "- implement: " + do_implement.to_string() + "\n\n";

report += "## Counts\n";
report += "| Stage | N |\n|------|---|\n";
report += "| Raw findings | " + raw_findings.len().to_string() + " |\n";
report += "| Verify queue | " + verify_queue.len().to_string() + " |\n";
report += "| Confirmed | " + confirmed.len().to_string() + " |\n";
report += "| Work items | " + work_items.len().to_string() + " |\n";
report += "| Implement results | " + implement_results.len().to_string() + " |\n";
report += "| Fixed/partial/already | " + fixed_n.to_string() + " |\n\n";

report += "## Plan summary\n";
report += plan_summary + "\n\n";

report += "## Confirmed findings\n";
for c in confirmed {
    report += "### " + trimmed(c.id) + " — " + trimmed(c.severity) + " — " + trimmed(c.title) + "\n";
    report += "- page: " + trimmed(c.page) + " lens: " + trimmed(c.lens) + "\n";
    report += "- issue: " + trimmed(c.issue) + "\n";
    report += "- evidence: " + trimmed(c.evidence) + "\n";
    report += "- code: " + trimmed(c.code_paths) + "\n\n";
}

report += "## Work items\n";
for w in work_items {
    report += "- **" + trimmed(w.id) + "** (" + trimmed(w.severity) + ") " + trimmed(w.title) + "\n";
    report += "  - test: " + trimmed(w.test_plan) + "\n";
    report += "  - fix: " + trimmed(w.fix_plan) + "\n";
}
report += "\n## Deferred\n";
if deferred.len() == 0 {
    report += "_none listed_\n";
} else {
    for d in deferred {
        report += "- " + trimmed(d.id) + ": " + trimmed(d.title) + " — " + trimmed(d.why) + "\n";
    }
}

report += "\n## Implement results\n";
if implement_results.len() == 0 {
    report += "_no implement agents_\n";
} else {
    for ir in implement_results {
        report += "### " + trimmed(ir.id) + " → `" + trimmed(ir.status) + "`\n";
        report += trimmed(ir.summary) + "\n";
        report += "- tests: " + trimmed(ir.tests_run) + "\n";
        report += "- files: " + trimmed(ir.files_changed) + "\n";
        if ir.blocked_reason != () && trimmed(ir.blocked_reason) != "" {
            report += "- blocked: " + trimmed(ir.blocked_reason) + "\n";
        }
        report += "\n";
    }
}

report += "## Skeptic panel\n";
for s in skeptic_out {
    report += "### " + trimmed(s.dimension) + " — **" + trimmed(s.verdict) + "**\n";
    if s.notes != () { report += trimmed(s.notes) + "\n"; }
    if s.residuals != () {
        for res in s.residuals {
            report += "- residual **" + trimmed(res.severity) + "**: " + trimmed(res.title);
            report += " — " + trimmed(res.evidence) + "\n";
        }
    }
    if s.blockers != () {
        for b in s.blockers {
            report += "- BLOCKER: " + trimmed(b) + "\n";
        }
    }
    report += "\n";
}

report += "## Next iteration\n";
report += "1. Review git diff; run `python -m pytest tests/webui/ -q` if not already green.\n";
report += "2. Re-capture screenshots if UI changed: `REACHY_CAPTURE_SCREENSHOTS=1 pytest tests/e2e/test_capture_screenshots.py`.\n";
report += "3. Re-run workflow `/ui-screenshot-iterate` (or workflow tool name `ui-screenshot-iterate`) for another pass.\n";
report += "4. Optional args: `#{ recapture: true, max_fixes: 8, implement: true, pages: [\"glance\",\"settings\"] }`.\n";

let report_path = write_scratch_file("report.md", report);

// Also drop a durable copy into the repo docs for the operator
let durable_prompt = "";
durable_prompt += "Write the iteration report into the repo for humans.\n";
durable_prompt += "REPO: " + repo + "\n";
durable_prompt += "Create or overwrite: " + repo + "/docs/UI_SCREENSHOT_ITERATE_LATEST.md\n";
durable_prompt += "Content follows (markdown). Do not wrap in code fences.\n\n";
durable_prompt += report + "\n";
durable_prompt += "\nAfter writing, run: git -C " + repo + " status -sb && git -C " + repo + " diff --stat\n";
durable_prompt += "Return a one-line summary of status.\n";
let durable = agent(durable_prompt, #{
    label: "write-report",
    capability_mode: "all",
});

let durable_note = "";
if durable != () && durable.success {
    durable_note = "docs/UI_SCREENSHOT_ITERATE_LATEST.md updated";
} else {
    durable_note = "durable report write skipped/failed — see scratch report";
}

complete(#{
    summary: "raw=" + raw_findings.len().to_string()
        + " confirmed=" + confirmed.len().to_string()
        + " work=" + work_items.len().to_string()
        + " fixedish=" + fixed_n.to_string()
        + " | " + durable_note,
    path: report_path,
    recapture_ok: recapture_ok,
    raw_findings: raw_findings.len(),
    confirmed: confirmed.len(),
    work_items: work_items.len(),
    fixed: fixed_n,
    implement: do_implement,
});
