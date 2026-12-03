# VPNPilot feature review — 2026-11-09

The app already covers its core job: tray controls, connection/auth detection,
editable presets, country/city browsing, catalog refresh, an optional imported
NetworkManager OpenVPN backend, diagnostics, setup guidance, and RPM packaging.
In-app sign-in is the highest-impact onboarding gap and is added in 0.6.0.

Recommended next additions, in priority order:

1. **Settings screen.** Expose backend/profile selection currently configured
   through `vpnpilot backend set` or settings.json. Include the existing refresh
   interval preference and a clear explanation of the selected backend.
2. **Immediate network-change status updates.** Subscribe to NetworkManager
   and logind events. The existing wake watchdog helps after suspend, but normal
   link changes and portal authentication can otherwise wait for polling
   (ten minutes by default). Refresh state without replaying connect commands.
3. **Save as preset from Browse.** Reuse the preset editor with the selected
   country/city/server prefilled. This joins two existing workflows with little
   new complexity. Favorites/recent locations can follow later.
4. **Connection details.** Show uptime and public IP with explicit refresh.
   The model/parser has public-IP support, but it is not displayed or carried
   through the connection workflow. Keep external IP lookups opt-in/explicit.
5. **Small redacted connection history.** Show actions and state changes for
   troubleshooting. First tighten the existing diagnostics redaction toward
   an allowlist; never include authentication transcripts or credentials.

Keep tunnel protection and policy (kill switch, DNS protection, split tunneling)
delegated to Proton/NetworkManager. If settings for them are exposed later,
show what the selected backend actually supports rather than implying VPNPilot
implements those protections.

Authentication compatibility was checked against the installed CLI's help and
command implementation and Proton's current official documentation:
[CLI usage](https://protonvpn.com/support/use-linux-cli) and
[release notes](https://protonvpn.com/support/release-notes-linux-cli).
The release notes identify 1.1.0 as the stable version and record security-key
authentication in 1.0.5. Tests use local fake CLIs; live account sign-in is a
separate user verification step.
