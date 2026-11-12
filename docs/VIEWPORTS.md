# Glance viewports

On phones up to 700 CSS pixels wide, Glance opens on Cam. Swipe or tap
**Cam**, **Modes**, or **Audio** to switch views. The main mode controls are
at least 52 CSS pixels high. Settings and e-stop remain in the header.
The camera takes the Cam pane on phones and preserves the saved view for
wider screens.

Tablet and desktop use the existing camera and controls layout. Open the
Puppet pane explicitly to use it. On a compact tablet the Puppet pane and
Modes share the available space.

Cam shows **Waiting for a camera frame…** for missing, stale or unreadable
frames and refreshes automatically. **Stream off** appears when the webcam
is disabled.

The header buttons, links and slider use hit areas of at least 44 × 44 CSS
pixels. Settings form controls, including the checkbox and radio inputs,
also use at least 44 × 44 CSS pixels. On phones, Wake Words uses cards\nwith listening, default, route and status controls. The Save listening set\nbutton applies to the whole list. Wider screens use the same form in a table.

Run the Glance viewport and touch checks with Playwright and Chromium.

```bash
python -m pytest tests/webui/test_glance_phone.py tests/webui/test_settings_touch.py
```

The test server uses synthetic state and bundled images. Physical browser
checks on a phone and desktop are a separate acceptance step.
