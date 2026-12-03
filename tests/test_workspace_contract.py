from __future__ import annotations

import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "app/static/index.html").read_text(encoding="utf-8")
JS = (ROOT / "app/static/workspace.js").read_text(encoding="utf-8")
GROUP_JS = (ROOT / "app/static/group-evidence.js").read_text(encoding="utf-8")
RADAR = (ROOT / "app/static/group-radar.js").read_text(encoding="utf-8")
FOUNDATION = (ROOT / "app/static/interface-foundation.js").read_text(encoding="utf-8")
SHELL = (ROOT / "app/static/mrz-shell.js").read_text(encoding="utf-8")
CSS = (ROOT / "app/static/workspace.css").read_text(encoding="utf-8")
API = (ROOT / "app/api.py").read_text(encoding="utf-8")
DERIVATIONS = (ROOT / "app/static/workspace-derivations.js").read_text(encoding="utf-8")
PEER_PRESSURE = (ROOT / "app/peer_pressure.py").read_text(encoding="utf-8")


class WorkspaceContractTests(unittest.TestCase):
    def test_symbol_workspace_uses_authoritative_observation_location(self) -> None:
        self.assertIn("detail?.current_price_location", JS)
        self.assertIn('id="symbolOverviewRows"', HTML)
        self.assertIn('id="symbolTimeline"', HTML)
        self.assertNotIn('id="symbolWorkspaceTabs"', HTML)

    def test_structural_sequence_uses_authoritative_maturity_details(self) -> None:
        self.assertIn("intelligence.recent_sequence_details", JS)
        self.assertIn('item.maturity === "developing" ? "developing" : ""', JS)
        self.assertIn('get(`${path}/structural-intelligence${suffix}`, signal)', JS)
        self.assertNotIn("inferStructuralSequence", JS)

    def test_persistent_navigation_and_routes(self) -> None:
        for route, label in (
            ("/mrz/watchlists", "Group Radar"),
            ("/mrz/symbols", "Symbol Workspace"),
            ("/mrz/alert-settings", "Alert Settings"),
            ("/mrz/location-distribution", "Location Distribution"),
            ("/mrz/formation-diagnostics", "Formation Diagnostics"),
            ("/mrz/events", "Events History"),
        ):
            with self.subTest(route=route):
                self.assertIn(route, SHELL)
                self.assertIn(f'@application.get("{route}"', API)
                self.assertIn(f'label: "{label}"', SHELL)
        self.assertNotIn('name: "overview"', SHELL)
        self.assertNotIn('name: "attention"', SHELL)
        self.assertIn('data-mrz-sidebar', HTML)
        self.assertIn('/static/mrz-shell.js', HTML)
        self.assertNotIn(">Views <", HTML)
        self.assertNotIn("data-diagnostics-trigger", HTML)
        trading = SHELL.split('section: "TRADING"', 1)[1].split('section: "RESEARCH"', 1)[0]
        self.assertNotIn('name: "pressure"', trading)
        self.assertNotIn('label: "Pressure"', trading)

    def test_group_member_board_exposes_current_authority_without_deferred_ote_ui(self) -> None:
        for label in (
            "MRZ Levels",
            "Route",
            "Location",
            "Near Miss",
        ):
            self.assertIn(label, GROUP_JS)
        for removed in ("OTE (1D)", "OTE (1W)", "Latest OTE Alert", "OTE feed not connected"):
            self.assertNotIn(removed, GROUP_JS)
        self.assertIn("symbolUrl(member.symbol)", GROUP_JS)

    def test_canonical_evidence_has_contextual_return_navigation(self) -> None:
        self.assertIn('id="symbolContextBackLink"', HTML)
        self.assertIn("function symbolReturnNavigation()", JS)
        self.assertIn('params.get("return")', JS)
        self.assertIn('ui.backNavigation(params.get("return"))', JS)
        self.assertIn('url.origin !== origin', FOUNDATION)
        self.assertIn('!url.pathname.startsWith("/mrz/")', FOUNDATION)
        self.assertIn('"Opportunity Comparison"', FOUNDATION)
        self.assertIn('"Group Evolution"', FOUNDATION)
        self.assertIn("configureSymbolReturnNavigation();", JS)
        self.assertIn(".symbol-context-back-link", CSS)
        mobile_rules = CSS.split("@media (max-width: 820px)", 1)[1]
        self.assertIn(".symbol-context-back-link { min-height: 44px;", mobile_rules)

    def test_event_history_has_contextual_group_evolution_return_navigation(self) -> None:
        self.assertIn('id="eventsContextBackLink"', HTML)
        self.assertIn("function configureEventsReturnNavigation()", JS)
        self.assertIn('new URLSearchParams(globalObject.location.search).get("return")', JS)
        self.assertIn('ui.backNavigation(new URLSearchParams(globalObject.location.search).get("return"))', JS)
        self.assertIn('!url.pathname.startsWith("/mrz/")', FOUNDATION)
        self.assertIn("configureEventsReturnNavigation();", JS)
        self.assertIn(".events-context-back-link", CSS)

    def test_docked_migration_path_excludes_parent_workspace_content(self) -> None:
        self.assertIn('body[data-chart-only="migration-path"] .workspace-sidebar', CSS)
        layout = (ROOT / "app/static/symbol-workspace.css").read_text(encoding="utf-8")
        self.assertIn('body[data-chart-only="migration-path"] .unified-symbol > :not(.symbol-maps)', layout)
        self.assertIn('.symbol-maps > :not(#symbolMigrationSlot)', layout)

    def test_group_overview_exposes_selection_sorting_and_responsive_table(self) -> None:
        self.assertNotIn('id="groupEvidenceSearch"', HTML)
        self.assertNotIn("state.search", GROUP_JS)
        self.assertIn('id="groupEvidenceSort"', HTML)
        self.assertIn('select.value = filter', RADAR)
        self.assertIn('onGroup: openGroup', GROUP_JS)
        self.assertIn('options.onGroup(group.id)', RADAR)
        mobile_rules = CSS.split("@media (max-width: 820px)", 1)[1]
        self.assertIn(".radar-chart-grid", mobile_rules)
        self.assertNotIn(".group-evidence-route { display: none; }", mobile_rules)

    def test_attention_and_events_have_distinct_scopes(self) -> None:
        self.assertNotIn("Recent tracked symbol events", HTML)
        self.assertIn("Events History", SHELL)
        self.assertIn("/api/mrz/events?limit=500", JS)
        self.assertNotIn("recentTrackedEventsToggle", GROUP_JS)

    def test_notification_controls_cover_scope_and_all_event_types(self) -> None:
        self.assertIn('href: "/mrz/alert-settings"', SHELL)
        self.assertIn('name: "alert-settings"', SHELL)
        self.assertIn('data-route-panel="alert-settings"', HTML)
        self.assertNotIn('id="alertSettingsDialog"', HTML)
        self.assertEqual(HTML.count('id="alertPreferencesForm"'), 1)
        self.assertIn("ALERTS ON/OFF", HTML)
        mobile_rules = CSS.split("@media (max-width: 820px)", 1)[1]
        self.assertNotIn(".workspace-navigation a { display: none; }", mobile_rules)
        self.assertIn('value="TRACKED_GROUPS_ONLY"', HTML)
        self.assertIn('value="ALL_SYMBOLS"', HTML)
        for control in (
            "prefActivation", "prefMigration", "prefNearMiss",
            "prefStructuralDevelopment",
        ):
            self.assertIn(f'id="{control}"', HTML)
        self.assertIn("Meaningful changes in MRZ migration structure.", HTML)
        self.assertIn('id="prefStructuralDevelopment" type="checkbox"', HTML)
        self.assertNotIn('id="prefStructuralDevelopment" type="checkbox" disabled', HTML)
        self.assertIn("structural_development_available", JS)
        self.assertNotIn('id="prefPressure"', HTML)
        self.assertIn("/api/notifications/preferences", JS)

    def test_inbox_is_the_only_header_notification_entry_point(self) -> None:
        self.assertNotIn('id="alertSettingsButton"', HTML)
        self.assertNotIn('id="alertScopeLabel"', HTML)
        self.assertNotIn('id="radarAlertsButton"', HTML)
        self.assertIn('id="notificationInboxButton"', HTML)
        self.assertIn('id="notificationUnreadBadge"', HTML)
        self.assertIn('href: "/mrz/alert-settings"', SHELL)

    def test_shared_sidebar_is_collapsible_persistent_and_mobile_safe(self) -> None:
        self.assertIn('id="sidebarToggle"', SHELL)
        self.assertIn('aria-controls="mrzWorkspaceMain"', SHELL)
        self.assertIn('aria-expanded', SHELL)
        self.assertIn('edge2.mrz.sidebar.collapsed', SHELL)
        self.assertIn('localStorage', SHELL)
        self.assertIn('body.classList.toggle("sidebar-collapsed", collapsed)', SHELL)
        self.assertIn('body.classList.toggle("nav-open", open)', SHELL)
        self.assertIn('id="mobileSidebarClose"', SHELL)
        self.assertIn('aria-controls="mrzWorkspaceSidebar"', HTML)
        self.assertIn('aria-expanded="false"', HTML)
        self.assertIn('body.sidebar-collapsed .workspace-shell', CSS)
        self.assertIn('body.group-opportunity-active.sidebar-collapsed .workspace-shell', CSS)
        self.assertIn('class="nav-icon"', SHELL)
        self.assertNotIn('nav-abbreviation', SHELL + CSS)
        for abbreviation in (">GR<", ">SY<", ">AL<", ">LD<", ">FD<", ">EV<"):
            self.assertNotIn(abbreviation, SHELL)
        mobile_rules = CSS.split("@media (max-width: 820px)", 1)[1]
        self.assertIn(".mobile-sidebar-close { position: absolute", mobile_rules)
        self.assertIn("height: 100dvh", mobile_rules)
        self.assertIn("overflow-y: auto", mobile_rules)
        self.assertIn("body.sidebar-collapsed .workspace-sidebar", mobile_rules)
        self.assertIn("body.group-opportunity-active .workspace-header { display: flex; }", mobile_rules)
        self.assertIn("@media (min-width: 641px) and (max-width: 1024px) and (min-height: 601px)", CSS)
        tablet_rules = CSS.split("@media (min-width: 641px) and (max-width: 1024px) and (min-height: 601px)", 1)[1]
        self.assertIn(".sidebar-toggle { display: flex; min-height: 44px; }", tablet_rules)
        self.assertIn("body.sidebar-collapsed .workspace-shell", tablet_rules)
        self.assertIn(".mobile-nav-button { display: none; }", tablet_rules)
        self.assertIn("(max-width: 1024px) and (max-height: 600px)", CSS)
        self.assertNotIn("@media (min-width: 641px) and (max-width: 1024px) {", CSS)

    def test_legacy_pressure_routes_redirect_to_operational_history(self) -> None:
        self.assertIn('@application.get("/mrz/pressure"', API)
        self.assertIn('f"/mrz/events?{urlencode(params)}"', API)
        self.assertIn("params = dict(request.query_params)", API)
        self.assertIn('normalized === "/mrz/pressure"', SHELL)
        self.assertIn('return "events"', SHELL)
        self.assertNotIn('data-route-panel="pressure"', HTML)
        self.assertNotIn('data-route-panel="pressure-history"', HTML)

    def test_location_distribution_reuses_canonical_buckets_on_its_own_route(self) -> None:
        distribution = HTML.split('data-route-panel="location-distribution"', 1)[1].split(
            'data-route-panel="events"', 1
        )[0]
        self.assertIn('id="locationFlowCanvas"', distribution)
        self.assertIn("function renderLocationDistribution()", JS)
        for key, label in (
            ("deep_discount", "Deep Discount"),
            ("shallow_discount", "Shallow Discount"),
            ("at_eqm", "At EQM"),
            ("shallow_premium", "Shallow Premium"),
            ("deep_premium", "Deep Premium"),
        ):
            with self.subTest(bucket=key):
                self.assertIn(f'{{ key: "{key}", label: "{label}"', DERIVATIONS)

    def test_location_distribution_shows_all_taxonomy_members_and_exact_flow_members(self) -> None:
        self.assertNotIn('id="locationContributorSearch"', HTML)
        self.assertNotIn("filterLocationTransitionMembers", DERIVATIONS)
        self.assertIn("deriveLocationTaxonomyMembers", DERIVATIONS)
        self.assertIn("members = cell.members", JS)
        self.assertIn("Sector Symbols", HTML)
        self.assertIn("Industry Symbols", JS)
        self.assertIn('data-location-symbol-filter="all"', HTML)
        self.assertIn('data-location-symbol-filter="lower"', HTML)
        self.assertIn('data-location-symbol-filter="unchanged"', HTML)
        self.assertIn('data-location-symbol-filter="higher"', HTML)
        self.assertIn("Comparison unavailable", JS)
        self.assertIn("Clear flow selection", HTML)
        self.assertIn("totals.comparable", JS)
        self.assertIn("totals.all", JS)
        self.assertIn("unavailable: categories.unavailable.length", DERIVATIONS)
        self.assertIn("/mrz/symbols?symbol=", JS)
        mobile_rules = CSS.split("@media (max-width: 820px)", 1)[1]
        self.assertNotIn(".location-contributors-section { display: none; }", mobile_rules)

    def test_location_distribution_preserves_underlying_research_helpers(self) -> None:
        self.assertNotIn('/static/heatmap-state.js', HTML)
        self.assertTrue((ROOT / "app/static/heatmap-state.js").exists())
        self.assertIn("deriveBreadthLeadership", DERIVATIONS)
        self.assertIn("deriveResearchInterpretation", DERIVATIONS)
        self.assertIn("deriveLocationTransitionHeatmap", DERIVATIONS)
        self.assertNotIn("directional pressure", HTML.split('data-route-panel="location-distribution"', 1)[1].split('data-route-panel="events"', 1)[0].lower())

    def test_location_distribution_exposes_canonical_history_and_flow_windows(self) -> None:
        for window in ("24H", "5D", "20D"):
            self.assertIn(f'data-location-window="{window}"', HTML)
        for target in (
            "locationCoverageCards",
            "locationCoverageStrip",
            "locationTaxonomyCards",
            "locationTaxonomyLevel",
            "locationTaxonomySort",
            "locationFlowCanvas",
            "locationContributorRows",
        ):
            self.assertIn(f'id="{target}"', HTML)
        for sort_label in (
            "Most Symbols Moving Lower",
            "Most Symbols Moving Higher",
            "Highest % Moving Lower",
            "Highest % Moving Higher",
            "Taxonomy A–Z",
        ):
            self.assertIn(sort_label, HTML)
        self.assertIn('locationTaxonomySort: "lower"', JS)
        self.assertIn('["lower", "higher", "lower_pct", "higher_pct", "name"]', JS)
        self.assertIn('`${Math.round(share * 100)}%`', JS)
        self.assertIn('↓ ${group.lower} lower (${percentage(group.lower_share)})', JS)
        self.assertIn('↑ ${group.higher} higher (${percentage(group.higher_share)})', JS)
        sort_handler = JS.split('$("#locationTaxonomySort")?.addEventListener("change"', 1)[1].split("});", 1)[0]
        self.assertNotIn("locationTaxonomySelection = null", sort_handler)
        self.assertNotIn("locationFlowSelection = null", sort_handler)
        for removed_target in (
            "locationTrendRows",
            "locationUniverseDisclosure",
            "locationStructuralRead",
            "locationFlowSummary",
            "locationDominantTransitions",
            "locationFlowFilters",
        ):
            self.assertNotIn(f'id="{removed_target}"', HTML)
        self.assertIn("/api/location-distribution/history?window=", JS)
        self.assertIn("derive.deriveLocationTaxonomyOverview", JS)
        self.assertIn("derive.deriveLocationTaxonomyFlow", JS)
        for label in (
            "Eligible",
            "Comparable",
            "New observations",
            "No new observations",
            "Unavailable / incomparable",
        ):
            self.assertIn(label, JS)
        self.assertIn("Same bucket does not imply stability", HTML)
        self.assertIn('aria-label="Scrollable structural location bucket flow"', HTML)
        route = HTML.split('data-route-panel="location-distribution"', 1)[1].split('data-route-panel="events"', 1)[0]
        self.assertLess(route.index('id="locationCoverageCards"'), route.index('id="locationTaxonomyHeading"'))
        self.assertLess(route.index('id="locationTaxonomyHeading"'), route.index('id="locationFlowHeading"'))
        self.assertLess(route.index('id="locationFlowHeading"'), route.index('id="locationContributorsHeading"'))

    def test_breadth_leadership_page_is_removed_but_legacy_route_is_preserved(self) -> None:
        self.assertNotIn('data-route-panel="breadth-leadership"', HTML)
        self.assertNotIn('name: "breadth-leadership"', SHELL)
        self.assertNotIn('label: "Breadth & Leadership"', SHELL)
        self.assertNotIn('Breadth research', GROUP_JS)
        self.assertIn('@application.get("/mrz/breadth-leadership"', API)
        self.assertIn('destination = "/mrz/location-distribution"', API)
        self.assertIn('normalized === "/mrz/breadth-leadership"', SHELL)
        self.assertIn('return "location-distribution"', SHELL)
        self.assertNotIn("data-breadth-window", HTML)
        for target in (
            "breadthMetrics",
            "researchInterpretationHeading",
            "researchInterpretationDimensions",
            "researchInterpretationNarrative",
            "researchInterpretationEvidence",
            "pressureConfirmationRows",
            "confirmationRates",
            "breadthLeaders",
            "breadthLaggards",
            "higherLowerDivergences",
            "lowerHigherDivergences",
            "migrationBreadth",
            "locationPressureRows",
        ):
            self.assertNotIn(f'id="{target}"', HTML)
        self.assertNotIn("derive.deriveBreadthLeadership", JS)
        self.assertNotIn("derive.deriveResearchInterpretation(report)", JS)
        self.assertNotIn('<h1>Pressure</h1>', HTML)

    def test_mrz_research_navigation_contains_only_supported_pages(self) -> None:
        research = SHELL.split('section: "RESEARCH"', 1)[1].split("],", 1)[0]
        self.assertIn('section: "RESEARCH"', SHELL)
        self.assertNotIn('section: "MRZ RESEARCH"', SHELL)
        self.assertIn('label: "Location Distribution"', research)
        self.assertIn('label: "Formation Diagnostics"', research)
        self.assertIn('label: "Events History"', research)
        self.assertNotIn("Breadth", research)

    def test_standalone_pressure_presentation_is_removed_but_analytics_are_preserved(self) -> None:
        for target in (
            "pressureSelectedContext",
            "pressureSummary",
            "pressureSources",
            "pressureAssetClasses",
            "pressureSectors",
            "pressureIndustries",
            "pressureDrilldown",
            "pressureDrilldownGroups",
            "pressureMap",
        ):
            self.assertNotIn(f'id="{target}"', HTML)
        for renderer in (
            "renderPressure()",
            "renderPressureSources",
            "renderPressureAssetClasses",
            "renderPressureTaxonomy",
            "renderPressureDrilldown",
        ):
            self.assertNotIn(renderer, JS)
        self.assertNotIn("pressureSelection", JS)
        self.assertNotIn("pressureNeutralExpanded", JS)
        self.assertNotIn("Universe Pressure", GROUP_JS)
        self.assertNotIn(".pressure-taxonomy-grid", CSS)
        self.assertNotIn('id="detailPressure"', HTML)
        self.assertNotIn('"taxonomy_pressure": build_taxonomy_pressure_report(', API)
        self.assertIn("def build_taxonomy_pressure_report(", PEER_PRESSURE)
        for helper in (
            "groupPressureSourcesByAssetClass",
            "pressureDrilldownMembers",
            "directionalTaxonomyDrilldown",
            "pressureDetailPresentation",
        ):
            self.assertIn(helper, DERIVATIONS)

    def test_group_evidence_belongs_to_watchlists_and_is_mobile_safe(self) -> None:
        watchlists = HTML.split('data-route-panel="watchlists"', 1)[1].split(
            'data-route-panel="attention"', 1
        )[0]
        self.assertIn("Group Radar", watchlists)
        self.assertNotIn("Recent tracked symbol events", watchlists)
        self.assertNotIn('data-route-panel="pressure"', HTML)
        for target in (
            "groupEvidenceTitle",
            "groupEvidenceMeta",
            "groupEvidenceContent",
        ):
            self.assertIn(f'id="{target}"', watchlists)
        for window in ("24H", "5D", "20D"):
            self.assertIn(f'data-group-window="{window}"', watchlists)
        self.assertIn("/api/group-evidence", GROUP_JS)
        self.assertNotIn("currentPressureGauge", GROUP_JS)
        self.assertNotIn('node("strong", "", "Group Evidence")', GROUP_JS)
        self.assertNotIn('node("details", "group-canonical-evidence panel")', GROUP_JS)
        self.assertNotIn("OTE feed not connected", GROUP_JS)
        mobile_rules = CSS[CSS.index("@media (max-width: 560px)") :]
        for selector in (".radar-evidence-cards", ".opportunity-sheet", ".manage-group-row"):
            self.assertIn(selector, mobile_rules)

    def test_location_bucket_flow_exposes_accessible_symbol_drilldown(self) -> None:
        for target in (
            "locationFlowCanvas",
            "locationFlowTargets",
            "locationContributorRows",
        ):
            self.assertIn(f'id="{target}"', HTML)
        self.assertNotIn("filterLocationTransitionMembers", DERIVATIONS)
        self.assertIn('button.setAttribute("aria-pressed"', JS)
        self.assertIn("item.start_location_label", JS)
        self.assertIn("item.current_location_label", JS)
        self.assertIn("item.comparison_observed_at", JS)
        self.assertIn("item.current_observed_at", JS)
        self.assertIn("item.has_new_observation", JS)
        self.assertIn('symbolLink(item.symbol, "Open details")', JS)
        self.assertIn("Path2D", FOUNDATION)
        self.assertIn("ui.drawBucketFlow", JS)
        self.assertIn("ui.drawBucketFlow", RADAR)
        self.assertIn("isPointInStroke", JS)
        self.assertIn(".location-flow-scroll", CSS)
        self.assertIn("overflow-x: auto", CSS)
        mobile_rules = CSS[CSS.index("@media (max-width: 560px)") :]
        self.assertIn(".location-contributors-table", mobile_rules)
        self.assertIn("display: block", mobile_rules)


if __name__ == "__main__":
    unittest.main()
