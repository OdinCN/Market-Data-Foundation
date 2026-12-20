import {
  FamilyAssetReader,
  type RuntimeFamily,
  type RuntimeAssetReader,
} from "./RuntimeFamily";
import {
  PERIODIC_READ_FAMILIES,
  READ_ONLY_RUNTIME_ASSET_READERS,
  RUNTIME_FAMILIES,
} from "./runtimeFamilies";
import { FINANCIAL, FinancialDailyWorkbench } from "./FinancialDailyWorkbench";
import {
  M3_PROFILE,
  JOLTS_PROFILE,
  CLAIMS_PROFILE,
  GDP_PROFILE,
  CPI_PROFILE,
  PPI_PROFILE,
  PCE_PROFILE,
  CONSUMPTION_PROFILE,
  EMPLOYMENT_PROFILE,
  RETAIL_PROFILE,
} from "./macroTimeSeriesProfile";
import { beijingToday, nowBeijingIso, toBeijingIso } from "./beijingTime";
import { useEffect, useMemo, useState } from "react";
import {
  request,
  type Catalog,
  type Directory,
  type Jobs,
  type Management,
  type Observability,
  type Query,
  type Transport,
} from "./api";
import { InterfacesPage, LocalReader } from "./WorkflowCatalog";
import { PackageSources } from "./PackageSources";
import { RuntimeAssets } from "./RuntimeAssets";
import { CpiOrdinaryQuery } from "./CpiOrdinaryQuery";
import { CpiTimeSeries } from "./CpiTimeSeries";
import { useCpiAvailability } from "./cpiTimeSeriesApi";
import { getPackages, type Packages } from "./packageApi";
import {
  pceRequest,
  readPce,
  validPceBinding,
  PCE_REFERENCE,
  type PceCatalog,
  type PceAssets,
  type PceEvidence,
} from "./pce";
import { collectionReadScope } from "./collectionReadScope";
import { CollectionWorkbench } from "./CollectionWorkbench";
import { OverviewPage, PlatformPage } from "./WorkflowRuntime";
import { Technical } from "./WorkflowTable";
import { useResource } from "./workflowHooks";
import {
  M3,
  JOLTS,
  joltsOperationMatches,
  CLAIMS,
  claimsOperationMatches,
  GDP,
  CPI,
  PPI,
  PCE,
  CONSUMPTION,
  PCE_OPERATION,
  catalogForOperation,
  project,
  keyOf,
  EMPLOYMENT,
  RETAIL,
  retailOperationMatches,
  employmentOperationMatches,
  sameKey,
} from "./workflowModel";
import { menus, route, type Navigate } from "./workflowRoute";
import "./style.css";
const icons = [
  "M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z",
  "M4 9h16v6H4z M8 5v4 M16 15v4 M5 19h14",
  "M12 3 21 8l-9 5-9-5 9-5z M3 13l9 5 9-5 M3 18l9 4 9-4",
  "M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0z M12 7v5l3 2",
  "M12 9a3 3 0 1 1 0 6 3 3 0 0 1 0-6z M12 2v3m0 14v3M22 12h-3M5 12H2",
];
// Query fields form one scope: partial links must never inherit a prior period.
function appRoute(readers: readonly RuntimeAssetReader[]) {
  const page = route();
  const cutoffReader =
    page.view === "assets" &&
    !page.fields.has("operation") &&
    readers.some(
      (reader) =>
        reader.historyCutoff &&
        reader.asset.identity === page.fields.get("asset") &&
        reader.asset.revision === page.fields.get("asset_revision"),
    );
  page.invalid ||= page.fields.has("reference")
    ? !page.fields.has("as_of")
    : page.fields.has("as_of") && !cutoffReader;
  return page;
}
export default function App({
  transport = fetch,
  initialQuery,
  runtimeFamilies = RUNTIME_FAMILIES,
}: {
  transport?: Transport;
  initialQuery?: Query;
  runtimeFamilies?: readonly RuntimeFamily[];
}) {
  const assetReaders = [...runtimeFamilies, ...READ_ONLY_RUNTIME_ASSET_READERS];
  const workbenchFamilies = [
    ...runtimeFamilies,
    ...PERIODIC_READ_FAMILIES.filter(
      (reader) => !runtimeFamilies.some((f) => sameKey(f.asset, reader.asset)),
    ),
  ];
  const [page, setPage] = useState(() => appRoute(assetReaders));
  const [collapsed, setCollapsed] = useState(false);
  const [dark, setDark] = useState(false);
  const [generation, setGeneration] = useState(0);
  const [defaultQuery] = useState<Query>(() => ({
    reference: initialQuery?.reference ?? beijingToday().slice(0, 7),
    as_of: initialQuery?.as_of ?? nowBeijingIso(),
  }));
  const reference = page.fields.get("reference");
  const asOf = page.fields.get("as_of");
  const activeReference =
    reference ??
    (page.fields.get("asset") === PCE.identity ||
    page.fields.get("operation") === PCE_OPERATION
      ? PCE_REFERENCE
      : defaultQuery.reference);
  const sourceAsOf = asOf ?? defaultQuery.as_of;
  const activeAsOf = toBeijingIso(sourceAsOf ?? "") || sourceAsOf;
  const query = useMemo<Query>(
    () => ({ reference: activeReference, as_of: activeAsOf }),
    [activeReference, activeAsOf],
  );
  useEffect(() => {
    const update = () => setPage(appRoute(assetReaders));
    window.addEventListener("hashchange", update);
    window.addEventListener("popstate", update);
    return () => {
      window.removeEventListener("hashchange", update);
      window.removeEventListener("popstate", update);
    };
  }, [runtimeFamilies]);
  const navigate: Navigate = (view, fields = {}, preserve = false) => {
    const hash =
      preserve && !page.invalid
        ? new URLSearchParams(page.fields)
        : new URLSearchParams();
    if (view === "collection" && page.view === "collection" && !page.invalid) {
      for (const key of [
        "execution_asset",
        "periodic_asset",
        "execution_schedule",
      ])
        if (!hash.has(key) && page.fields.has(key))
          hash.set(key, page.fields.get(key)!);
    }
    if (
      ["assets", "access", "collection", "services", "interfaces"].includes(
        view,
      ) &&
      !hash.has("package") &&
      page.fields.has("package")
    )
      hash.set("package", page.fields.get("package")!);
    hash.delete("page");
    hash.set("ui", "r5");
    hash.set(
      "view",
      view === "services"
        ? "assets"
        : view === "interfaces"
          ? "platform"
          : view,
    );
    if (view === "services") hash.set("tab", "local");
    if (view === "interfaces") hash.set("tab", "diagnostics");
    if (!hash.has("reference") && query.reference)
      hash.set("reference", query.reference);
    if (!hash.has("as_of") && query.as_of) hash.set("as_of", query.as_of);
    for (const [key, value] of Object.entries(fields))
      value === null ? hash.delete(key) : hash.set(key, value);
    if (
      (fields.asset === PCE.identity || fields.operation === PCE_OPERATION) &&
      !("reference" in fields)
    )
      hash.set("reference", PCE_REFERENCE);
    // Selecting a registered asset opens its current data. A dated link can
    // supply its own scope; the legacy monthly reader's default is unrelated.
    if (
      hash.get("view") === "assets" &&
      fields.asset &&
      assetReaders.some((family) => family.asset.identity === fields.asset) &&
      !("as_of" in fields) &&
      !("reference" in fields)
    ) {
      hash.delete("as_of");
      hash.delete("reference");
    }
    location.hash = hash.toString();
    setPage(appRoute(assetReaders));
    const selectingStrategy =
      view === "collection" &&
      page.view === "collection" &&
      page.fields.get("tab") === "periodic" &&
      "schedule" in fields;
    if (!selectingStrategy)
      document.querySelector("main")?.scrollIntoView?.({ block: "start" });
  };
  const directory = useResource<Directory>(
    (signal) => request(transport, "/api/r5/sources", {}, signal),
    [transport, generation, page.invalid],
    !page.invalid,
  );
  const packages = useResource<Packages>(
    (signal) => getPackages(transport, signal),
    [transport, generation, page.invalid],
    !page.invalid && ["access", "assets", "collection"].includes(page.view),
  );
  const management = useResource<Management>(
    (signal) => request(transport, "/api/r3/management", undefined, signal),
    [transport, generation, page.invalid],
    !page.invalid,
  );
  const observes = page.view === "overview" || page.view === "platform";
  const observation = useResource<Observability>(
    (signal) => request(transport, "/api/r5/observability", undefined, signal),
    [transport, generation, observes, page.invalid],
    observes && !page.invalid,
  );
  const summaryJobs = useResource<Jobs>(
    (signal) =>
      request(
        transport,
        "/api/r5/cpi/jobs",
        page.fields.get("job") ? { job_identity: page.fields.get("job")! } : {},
        signal,
      ),
    [
      transport,
      generation,
      page.view === "overview",
      page.invalid,
      page.fields.get("job"),
    ],
    page.view === "overview" && !page.invalid,
  );
  const identity = page.fields.get("asset");
  const revision = page.fields.get("asset_revision");
  const operation = page.fields.get("operation");
  // Reset a new form when its target changes. Selecting a row in a global
  // list must preserve its filters, and leaving a form must preserve its receipt.
  const targetScope = JSON.stringify([
    identity,
    revision,
    operation,
    page.fields.get("mode"),
  ]);
  const [collectionScope, setCollectionScope] = useState(targetScope);
  if (
    page.view === "collection" &&
    (page.fields.get("tab") ?? "new") === "new" &&
    collectionScope !== targetScope
  ) {
    setCollectionScope(targetScope);
  }

  const operationEntry = directory.data?.entries.find(
    (e) => e.identity === operation,
  );
  const key =
    identity && revision ? { identity, revision } : operationEntry?.asset;
  const wantsCatalog =
    (page.view === "collection" ||
      (page.view === "assets" && !!(identity || operation))) &&
    (!operation || sameKey(operationEntry?.asset, CPI)) &&
    ((!identity && !operation) || sameKey(key, CPI));
  const macroIdentity = identity ?? operationEntry?.asset?.identity;
  const macroProfile =
    macroIdentity === M3.identity
      ? M3_PROFILE
      : macroIdentity === JOLTS.identity
        ? JOLTS_PROFILE
        : macroIdentity === CLAIMS.identity
          ? CLAIMS_PROFILE
          : macroIdentity === GDP.identity
            ? GDP_PROFILE
            : macroIdentity === CONSUMPTION.identity
              ? CONSUMPTION_PROFILE
              : macroIdentity === RETAIL.identity
                ? RETAIL_PROFILE
                : macroIdentity === EMPLOYMENT.identity
                  ? EMPLOYMENT_PROFILE
                  : macroIdentity === PCE.identity
                    ? PCE_PROFILE
                    : macroIdentity === PPI.identity
                      ? PPI_PROFILE
                      : CPI_PROFILE;
  const collectionList =
    page.view === "collection" &&
    ["periodic", "executions"].includes(page.fields.get("tab") ?? "new");
  const collectionScopeRead = collectionReadScope(
    page,
    page.invalid,
    key ?? undefined,
  );
  const collectionFilter = collectionScopeRead.filter;
  const pollMacro = (profile: typeof CPI_PROFILE) =>
    page.view === "collection" &&
    (!collectionList || macroIdentity === profile.asset.identity);
  const readMacroStatus = (profile: typeof CPI_PROFILE, ordinary: boolean) =>
    collectionList
      ? !page.invalid &&
        collectionScopeRead.reads(profile.asset) &&
        (operation
          ? ordinary
          : sameKey(collectionScopeRead.selected, profile.asset) ||
            collectionFilter === keyOf(profile.asset))
      : ordinary;
  const collectionAvailability = (
    profile: typeof CPI_PROFILE,
    availability: ReturnType<typeof useCpiAvailability>,
  ) => ({
    ...availability,
    discover:
      collectionList &&
      collectionScopeRead.reads(profile.asset) &&
      (!operation ||
        (page.fields.has(collectionScopeRead.field) &&
          collectionFilter === "all")),
  });
  const cpiAvailability = useCpiAvailability(
    transport,
    generation,
    readMacroStatus(
      CPI_PROFILE,
      !page.invalid &&
        (!collectionList ||
          page.fields.get("tab") !== "periodic" ||
          collectionFilter !== keyOf(RETAIL)) &&
        (!collectionList || collectionFilter !== keyOf(JOLTS)) &&
        (macroIdentity !== M3.identity || collectionList) &&
        (macroIdentity !== JOLTS.identity || collectionList) &&
        (!collectionList || collectionFilter !== keyOf(CLAIMS)) &&
        (macroIdentity !== CLAIMS.identity || collectionList) &&
        (!collectionList || collectionFilter !== keyOf(GDP)) &&
        (macroIdentity !== GDP.identity || collectionList) &&
        (macroIdentity !== CONSUMPTION.identity || collectionList) &&
        (macroIdentity !== RETAIL.identity ||
          (collectionList && collectionFilter !== keyOf(RETAIL))) &&
        (macroIdentity !== EMPLOYMENT.identity ||
          (collectionList && collectionFilter !== keyOf(EMPLOYMENT))) &&
        (macroIdentity !== PCE.identity ||
          (collectionList && collectionFilter !== keyOf(PCE))) &&
        (identity !== PPI.identity ||
          (collectionList && collectionFilter !== keyOf(PPI))) &&
        ["assets", "collection"].includes(page.view) &&
        operationEntry?.asset?.identity !== PPI.identity &&
        (!operation ||
          (!!operationEntry?.asset &&
            (!identity || identity === operationEntry.asset.identity) &&
            (!revision || revision === operationEntry.asset.revision))),
    ),
    pollMacro(CPI_PROFILE),
  );
  const ppiAvailability = useCpiAvailability(
    transport,
    generation,
    readMacroStatus(
      PPI_PROFILE,
      !page.invalid &&
        ["assets", "collection"].includes(page.view) &&
        ((identity === PPI.identity &&
          (!revision || revision === PPI.revision) &&
          !operation) ||
          (page.view === "collection" &&
            !operation &&
            collectionList &&
            (collectionFilter === "all" || collectionFilter === keyOf(PPI)))),
    ),
    pollMacro(PPI_PROFILE),
    PPI_PROFILE,
  );
  const pceAvailability = useCpiAvailability(
    transport,
    generation,
    readMacroStatus(
      PCE_PROFILE,
      !page.invalid &&
        ["assets", "collection"].includes(page.view) &&
        ((macroIdentity === PCE.identity &&
          (!revision || revision === PCE.revision) &&
          (!operation || operation === PCE_OPERATION)) ||
          // A selected execution's operation scopes its detail, not the global
          // list's independent PCE protocol discovery.
          (collectionList &&
            (collectionFilter === "all" || collectionFilter === keyOf(PCE)))),
    ),
    pollMacro(PCE_PROFILE),
    PCE_PROFILE,
  );
  const employmentAvailability = useCpiAvailability(
    transport,
    generation,
    readMacroStatus(
      EMPLOYMENT_PROFILE,
      !page.invalid &&
        ["assets", "collection"].includes(page.view) &&
        (!operation || employmentOperationMatches(operationEntry)) &&
        ((macroIdentity === EMPLOYMENT.identity &&
          (!revision || revision === EMPLOYMENT.revision)) ||
          (collectionList &&
            (collectionFilter === "all" ||
              collectionFilter === keyOf(EMPLOYMENT)))),
    ),
    pollMacro(EMPLOYMENT_PROFILE),
    EMPLOYMENT_PROFILE,
  );
  const retailAvailability = useCpiAvailability(
    transport,
    generation,
    readMacroStatus(
      RETAIL_PROFILE,
      !page.invalid &&
        ["assets", "collection"].includes(page.view) &&
        (!operation || retailOperationMatches(operationEntry)) &&
        ((macroIdentity === RETAIL.identity &&
          (!revision || revision === RETAIL.revision)) ||
          (collectionList &&
            (collectionFilter === "all" ||
              collectionFilter === keyOf(RETAIL)))),
    ),
    pollMacro(RETAIL_PROFILE),
    RETAIL_PROFILE,
  );
  const consumptionAvailability = useCpiAvailability(
    transport,
    generation,
    readMacroStatus(
      CONSUMPTION_PROFILE,
      !page.invalid &&
        ["assets", "collection"].includes(page.view) &&
        ((macroIdentity === CONSUMPTION.identity &&
          (!revision || revision === CONSUMPTION.revision)) ||
          (collectionList &&
            !operation &&
            (collectionFilter === "all" ||
              collectionFilter === keyOf(CONSUMPTION)))),
    ),
    pollMacro(CONSUMPTION_PROFILE),
    CONSUMPTION_PROFILE,
  );
  const gdpAvailability = useCpiAvailability(
    transport,
    generation,
    readMacroStatus(
      GDP_PROFILE,
      !page.invalid &&
        ["assets", "collection"].includes(page.view) &&
        ((macroIdentity === GDP.identity &&
          (!revision || revision === GDP.revision)) ||
          (collectionList &&
            (collectionFilter === "all" || collectionFilter === keyOf(GDP)))),
    ),
    pollMacro(GDP_PROFILE),
    GDP_PROFILE,
  );
  const m3Availability = useCpiAvailability(
    transport,
    generation,
    readMacroStatus(
      M3_PROFILE,
      !page.invalid &&
        ["assets", "collection"].includes(page.view) &&
        ((macroIdentity === M3.identity &&
          (!revision || revision === M3.revision) &&
          !operation) ||
          (collectionList &&
            !operation &&
            (collectionFilter === "all" || collectionFilter === keyOf(M3)))),
    ),
    pollMacro(M3_PROFILE),
    M3_PROFILE,
  );
  const joltsAvailability = useCpiAvailability(
    transport,
    generation,
    readMacroStatus(
      JOLTS_PROFILE,
      !page.invalid &&
        ["assets", "collection"].includes(page.view) &&
        (!operation || joltsOperationMatches(operationEntry)) &&
        ((macroIdentity === JOLTS.identity &&
          (!revision || revision === JOLTS.revision)) ||
          (collectionList &&
            (collectionFilter === "all" || collectionFilter === keyOf(JOLTS)))),
    ),
    pollMacro(JOLTS_PROFILE),
    JOLTS_PROFILE,
  );
  const claimsAvailability = useCpiAvailability(
    transport,
    generation,
    readMacroStatus(
      CLAIMS_PROFILE,
      !page.invalid &&
        ["assets", "collection"].includes(page.view) &&
        (!operation || claimsOperationMatches(operationEntry)) &&
        ((macroIdentity === CLAIMS.identity &&
          (!revision || revision === CLAIMS.revision)) ||
          (collectionList &&
            (collectionFilter === "all" ||
              collectionFilter === keyOf(CLAIMS)))),
    ),
    pollMacro(CLAIMS_PROFILE),
    CLAIMS_PROFILE,
  );
  const macroAvailability =
    macroProfile.id === "m3"
      ? m3Availability
      : macroProfile.id === "jolts"
        ? joltsAvailability
        : macroProfile.id === "claims"
          ? claimsAvailability
          : macroProfile.id === "gdp"
            ? gdpAvailability
            : macroProfile.id === "consumption"
              ? consumptionAvailability
              : macroProfile.id === "retail"
                ? retailAvailability
                : macroProfile.id === "employment"
                  ? employmentAvailability
                  : macroProfile.id === "pce"
                    ? pceAvailability
                    : macroProfile.id === "ppi"
                      ? ppiAvailability
                      : cpiAvailability;
  const catalog = useResource<Catalog>(
    (signal) => request(transport, "/api/r5/cpi", query, signal),
    [transport, generation, query, wantsCatalog, page.view, page.invalid],
    wantsCatalog && !page.invalid && cpiAvailability.legacy,
  );
  const readCatalog = operation
    ? catalogForOperation(catalog.data, operationEntry)
    : catalog.data;
  const pceCatalog = useResource<PceCatalog>(
    async (signal) => {
      const c = await pceRequest<PceCatalog>(transport, "/api/pce/catalog", {
        signal,
      });
      if (
        c.source_qualified !== false ||
        !validPceBinding(c.binding) ||
        !validPceBinding(c.submission?.binding)
      )
        throw new Error("pce_binding_mismatch");
      return c;
    },
    [transport, generation, page.invalid],
    !page.invalid,
  );
  const wantsPce =
    ["assets", "services"].includes(page.view) &&
    sameKey(key, PCE) &&
    (!operation || operation === PCE_OPERATION);
  // Navigation also carries reference/as_of; only an explicit version pins
  // the compatibility reader when the PCE time-series service is available.
  const pceExactVersion = wantsPce && page.fields.has("version");
  const pceEvidence = useResource<PceEvidence>(
    async (signal) => {
      const inventory = await pceRequest<PceAssets>(
        transport,
        "/api/pce/assets",
        { signal },
      );
      if (
        !validPceBinding(inventory.binding) ||
        !Array.isArray(inventory.versions)
      )
        throw new Error("pce_inventory_mismatch");
      let reading = null;
      try {
        reading = await readPce(
          transport,
          key ? query.reference! : PCE_REFERENCE,
          query.as_of!,
          undefined,
          signal,
        );
      } catch {
        /* Inventory is not proof of readability. */
      }
      return { catalog: pceCatalog.data!, assets: inventory, reading };
    },
    [transport, generation, query, wantsPce, pceCatalog.data, page.view],
    wantsPce &&
      (pceAvailability.legacy || pceExactVersion) &&
      !!pceCatalog.data &&
      !page.invalid,
  );
  const model = project(
    directory.data,
    readCatalog,
    management.data,
    pceCatalog.data,
    pceEvidence.data,
  );
  const source = model.interfaces.find((i) => i.id === operation);
  const asset = model.assets.find((a) => sameKey(a.key, key));
  const family = assetReaders.find(
    (f) =>
      identity === f.asset.identity &&
      (!revision || revision === f.asset.revision) &&
      (!operation || sameKey(source?.asset, f.asset)),
  );
  const registeredFamily = runtimeFamilies.find((f) =>
    sameKey(f.asset, family?.asset),
  );
  const registeredCollection = registeredFamily?.collection;
  const readerOnly = !!family && !registeredFamily;
  const familyCollectionEntry =
    !registeredCollection?.requireCatalogBinding ||
    packages.data?.packages.some((p) =>
      p.assets.some((a) =>
        a.revisions.some(
          (r) =>
            sameKey(r.definition_ref, family?.asset) &&
            r.collect != null &&
            r.collect.allowed !== false,
        ),
      ),
    );
  const registeredFamilies = workbenchFamilies.filter((f) =>
    packages.data?.packages.some((p) =>
      p.assets.some((a) =>
        a.revisions.some((r) => sameKey(r.definition_ref, f.asset)),
      ),
    ),
  );
  const financialExact =
    identity === FINANCIAL.identity &&
    (!revision || revision === FINANCIAL.revision) &&
    !operation;
  const routeFamilies =
    page.view === "assets"
      ? assetReaders
      : page.view === "collection"
        ? workbenchFamilies
        : runtimeFamilies;
  const invalidIdentity = !!(
    directory.data &&
    ((operation && !source) ||
      (identity &&
        ((revision &&
          !asset &&
          !sameKey(key, PPI) &&
          !sameKey(key, PCE) &&
          !sameKey(key, EMPLOYMENT) &&
          !sameKey(key, RETAIL) &&
          !sameKey(key, CONSUMPTION) &&
          !sameKey(key, GDP) &&
          !sameKey(key, M3) &&
          !sameKey(key, JOLTS) &&
          !sameKey(key, CLAIMS) &&
          !sameKey(key, FINANCIAL) &&
          !routeFamilies.some((f) => sameKey(key, f.asset))) ||
          (!revision &&
            (page.view !== "assets" ||
              !!operation ||
              page.fields.has("version"))))) ||
      (revision && !identity) ||
      (source &&
        identity &&
        (!source.asset ||
          !sameKey(source.asset, { identity, revision: revision! }))) ||
      (page.fields.has("component") &&
        !model.components.some((c) => c.id === page.fields.get("component"))))
  );
  const missingMapping =
    !!source &&
    !source.asset &&
    ["assets", "collection", "services"].includes(page.view);
  const selectedAsset =
    invalidIdentity || missingMapping || (operation && !source)
      ? undefined
      : asset;
  const menu = menus.find((m) => m[0] === page.view)!;
  const busy =
    m3Availability.busy ||
    joltsAvailability.busy ||
    claimsAvailability.busy ||
    gdpAvailability.busy ||
    cpiAvailability.busy ||
    ppiAvailability.busy ||
    pceAvailability.busy ||
    packages.busy ||
    directory.busy ||
    catalog.busy ||
    pceEvidence.busy ||
    management.busy ||
    observation.busy;
  const localReader =
    selectedAsset &&
    (!sameKey(selectedAsset.key, CPI) || cpiAvailability.legacy) &&
    (sameKey(selectedAsset.key, CPI) ||
      (sameKey(selectedAsset.key, PCE) &&
        (pceAvailability.legacy || pceExactVersion))) ? (
      <LocalReader
        key={`${identity}:${revision}:${operation}`}
        catalog={readCatalog}
        pce={selectedAsset.pce}
        route={page}
        query={query}
        transport={transport}
        generation={generation}
        selectCpiVersion={(version) => navigate("assets", { version }, true)}
        selectPceVersion={(version) =>
          navigate(
            "assets",
            {
              version,
              reference: PCE_REFERENCE,
              as_of: selectedAsset.pce!.assets.as_of,
            },
            true,
          )
        }
        setQuery={(q, version) => {
          const hash = new URLSearchParams(page.fields);
          if (version) hash.set("version", version);
          else hash.delete("version");
          hash.set("reference", q.reference!);
          hash.set("as_of", q.as_of!);
          history.replaceState(null, "", `#${hash}`);
          setPage(appRoute(assetReaders));
        }}
      />
    ) : null;
  const ordinaryQuery =
    selectedAsset &&
    sameKey(selectedAsset.key, CPI) &&
    cpiAvailability.legacy ? (
      <CpiOrdinaryQuery
        key={`ordinary:${identity}:${revision}:${operation ?? ""}:${query.reference ?? ""}`}
        transport={transport}
        initialReference={query.reference ?? ""}
        operationId={operation ?? null}
        entries={selectedAsset.interfaces.map((entry) => entry.dto)}
        readExact={(result) =>
          navigate(
            "assets",
            {
              asset: result.definition_ref.identity,
              asset_revision: result.definition_ref.revision,
              operation: result.operation_id ?? null,
              version: result.version_identity ?? null,
              reference: result.reference,
              as_of: result.decision_at,
              tab: "local",
            },
            true,
          )
        }
      />
    ) : null;
  return (
    <div
      className={`shell ${dark ? "dark" : ""} ${collapsed ? "collapsed" : ""}`}
    >
      <aside className="sidebar">
        <a
          className="brand"
          href="#ui=r5&view=overview"
          aria-label="Market Data Foundation"
        >
          <img src="/mdf-data-hub.png" alt="" />
          <span>
            Market Data
            <br />
            Foundation
          </span>
        </a>
        <nav aria-label="一级导航">
          {menus.map(([view, name], index) => (
            <button
              type="button"
              key={view}
              title={name}
              aria-label={name}
              aria-current={page.view === view ? "page" : undefined}
              onClick={() =>
                navigate(view, {
                  asset: identity,
                  asset_revision: revision,
                  operation,
                  version: page.fields.get("version"),
                  package: page.fields.get("package"),
                })
              }
            >
              <svg viewBox="0 0 24 24" aria-hidden="true">
                <path d={icons[index]} />
              </svg>
              <span className="nav-label">{name}</span>
            </button>
          ))}
        </nav>
        <button
          className="collapse"
          aria-label={collapsed ? "展开侧栏" : "收起侧栏"}
          onClick={() => setCollapsed(!collapsed)}
        >
          {collapsed ? "»" : "« 收起侧栏"}
        </button>
        <small className="scope-indicator">R5 · 开发候选</small>
      </aside>
      <div className="workspace">
        <header>
          <span className="header-context">
            MDF 控制台 <span className="muted"> / {menu[1]}</span>
          </span>
          <div className="header-actions">
            <button
              aria-label="切换主题"
              aria-pressed={dark}
              onClick={() => setDark(!dark)}
            >
              {dark ? "☀ 亮色" : "☾ 深色"}
            </button>
            {(page.view !== "collection" ||
              !!family ||
              cpiAvailability.legacy ||
              invalidIdentity ||
              (!cpiAvailability.data && !cpiAvailability.failure) ||
              ((page.fields.get("tab") ?? "new") === "new" &&
                !sameKey(key, CPI))) && (
              <button
                aria-label="刷新"
                disabled={
                  page.invalid ||
                  (collectionList ? directory.busy || packages.busy : busy)
                }
                onClick={() => setGeneration((g) => g + 1)}
              >
                ↻ 刷新
              </button>
            )}
          </div>
        </header>
        <main>
          <div className="heading">
            <h1>{menu[1]}</h1>
            <p>{menu[2]}</p>
          </div>
          {page.invalid ? (
            <p role="alert" className="inline-notice">
              无法定位此链接：路由或关联参数无效。请选择一级导航继续。
            </p>
          ) : (
            <>
              {directory.failure && (
                <div role="alert">
                  目录暂不可读取。<Technical>{directory.failure}</Technical>
                </div>
              )}
              {invalidIdentity && (
                <p role="alert">
                  关联对象缺失或身份冲突：资产、修订与来源必须精确匹配，未改选其他对象。
                </p>
              )}
              {missingMapping && (
                <p role="status">
                  该接口无已准入
                  Definition，关联资产映射不可用，未创建虚构资产。
                </p>
              )}
              {page.view === "overview" && (
                <OverviewPage
                  data={observation.data}
                  jobs={summaryJobs.data}
                  failure={observation.failure}
                  navigate={navigate}
                />
              )}
              {page.view !== "overview" && (
                <section className="content-panel">
                  {page.view === "access" && (
                    <PackageSources
                      data={packages.data}
                      busy={packages.busy}
                      failure={packages.failure}
                      route={page}
                      navigate={navigate}
                      transport={transport}
                      changed={() => setGeneration((g) => g + 1)}
                    />
                  )}
                  {page.view === "assets" && (
                    <RuntimeAssets
                      family={
                        family && !invalidIdentity
                          ? {
                              title: family.title,
                              content: (
                                <FamilyAssetReader
                                  key={`${keyOf(family.asset)}:${page.fields.get("period") ?? ""}:${page.fields.get("weekly_source") ?? ""}`}
                                  family={family}
                                  transport={transport}
                                  route={page}
                                  navigate={navigate}
                                  generation={generation}
                                />
                              ),
                            }
                          : undefined
                      }
                      profile={macroProfile}
                      financial={
                        financialExact && !invalidIdentity ? (
                          <FinancialDailyWorkbench
                            key={`${identity}:${revision}`}
                            route={page}
                            navigate={navigate}
                            transport={transport}
                            generation={generation}
                            embedded
                          />
                        ) : undefined
                      }
                      data={packages.data}
                      busy={packages.busy}
                      failure={packages.failure}
                      route={page}
                      navigate={navigate}
                      cpi={
                        !macroAvailability.legacy &&
                        !pceExactVersion &&
                        (!!macroAvailability.data ||
                          !!macroAvailability.failure) &&
                        !invalidIdentity &&
                        !missingMapping &&
                        identity === macroProfile.asset.identity &&
                        (!revision ||
                          revision === macroProfile.asset.revision) &&
                        (!operation ||
                          (macroProfile.id === "jolts"
                            ? joltsOperationMatches(operationEntry)
                            : macroProfile.id === "claims"
                              ? claimsOperationMatches(operationEntry)
                              : macroProfile.id === "retail"
                                ? retailOperationMatches(operationEntry)
                                : macroProfile.id === "employment"
                                  ? employmentOperationMatches(operationEntry)
                                  : macroProfile.id === "gdp"
                                    ? sameKey(operationEntry?.asset, GDP)
                                    : sameKey(
                                        selectedAsset?.key,
                                        macroProfile.asset,
                                      ))) ? (
                          <>
                            <CpiTimeSeries
                              profile={macroProfile}
                              initialReleaseEvent={page.fields.get(
                                "release_event",
                              )}
                              initialReleaseEvidence={page.fields.get(
                                "release_evidence",
                              )}
                              transport={transport}
                              availability={macroAvailability}
                            />
                          </>
                        ) : undefined
                      }
                      cpiAction={
                        !readerOnly &&
                        familyCollectionEntry && (
                          <button
                            onClick={() =>
                              navigate("collection", {
                                asset: family
                                  ? family.asset.identity
                                  : financialExact
                                    ? FINANCIAL.identity
                                    : macroProfile.asset.identity,
                                asset_revision: family
                                  ? family.asset.revision
                                  : financialExact
                                    ? FINANCIAL.revision
                                    : macroProfile.asset.revision,
                                operation: null,
                                tab: "new",
                              })
                            }
                          >
                            采集数据
                          </button>
                        )
                      }
                      reference={
                        selectedAsset ? (
                          <>
                            <h3>{selectedAsset.label}</h3>
                            <p>
                              代码合同参考；运行接入与资产可见性以上方目录为准。
                            </p>
                            <div className="linked-interfaces">
                              {selectedAsset.interfaces.map((entry) => (
                                <button
                                  key={entry.id}
                                  aria-pressed={source?.id === entry.id}
                                  onClick={() =>
                                    navigate(
                                      "assets",
                                      { operation: entry.id, version: null },
                                      true,
                                    )
                                  }
                                >
                                  {entry.source} · {entry.variant}
                                </button>
                              ))}
                            </div>
                            {ordinaryQuery}
                            <button
                              onClick={() =>
                                navigate("collection", {
                                  asset: selectedAsset.key.identity,
                                  asset_revision: selectedAsset.key.revision,
                                  operation,
                                  tab: "new",
                                })
                              }
                            >
                              采集任务 →
                            </button>
                            {!localReader && (
                              <p>
                                {selectedAsset.catalog?.classification ===
                                "capability_not_configured"
                                  ? "未绑定本地读取范围，持有与发布状态待确认"
                                  : "该资产尚无通用 Web Reader 绑定或当前读取范围不可核实。"}
                              </p>
                            )}
                            {localReader}
                          </>
                        ) : null
                      }
                      reader={localReader}
                      ordinary={ordinaryQuery}
                    />
                  )}
                  {page.view === "collection" && (
                    <CollectionWorkbench
                      key={collectionScope}
                      assets={model.assets}
                      families={registeredFamilies}
                      financialRegistered={
                        packages.data?.packages.some((p) =>
                          p.assets.some(
                            (a) =>
                              a.identity === FINANCIAL.identity &&
                              a.revisions.some(
                                (r) =>
                                  r.definition_ref.revision ===
                                  FINANCIAL.revision,
                              ),
                          ),
                        ) ?? false
                      }
                      asset={selectedAsset}
                      source={invalidIdentity ? undefined : source}
                      invalidIdentity={invalidIdentity || missingMapping}
                      route={page}
                      navigate={navigate}
                      transport={transport}
                      generation={generation}
                      cpiAvailability={collectionAvailability(
                        CPI_PROFILE,
                        cpiAvailability,
                      )}
                      ppiAvailability={collectionAvailability(
                        PPI_PROFILE,
                        ppiAvailability,
                      )}
                      pceAvailability={collectionAvailability(
                        PCE_PROFILE,
                        pceAvailability,
                      )}
                      employmentAvailability={collectionAvailability(
                        EMPLOYMENT_PROFILE,
                        employmentAvailability,
                      )}
                      retailAvailability={collectionAvailability(
                        RETAIL_PROFILE,
                        retailAvailability,
                      )}
                      consumptionAvailability={collectionAvailability(
                        CONSUMPTION_PROFILE,
                        consumptionAvailability,
                      )}
                      m3Availability={collectionAvailability(
                        M3_PROFILE,
                        m3Availability,
                      )}
                      joltsAvailability={collectionAvailability(
                        JOLTS_PROFILE,
                        joltsAvailability,
                      )}
                      claimsAvailability={collectionAvailability(
                        CLAIMS_PROFILE,
                        claimsAvailability,
                      )}
                      gdpAvailability={collectionAvailability(
                        GDP_PROFILE,
                        gdpAvailability,
                      )}
                    />
                  )}
                  {page.view === "platform" && (
                    <PlatformPage
                      data={observation.data}
                      management={management.data}
                      requestedAt={management.startedAt}
                      instances={model.instances}
                      route={page}
                      navigate={navigate}
                      failure={management.failure ?? observation.failure}
                    />
                  )}
                  {page.view === "platform" &&
                    page.fields.get("tab") === "diagnostics" &&
                    !page.fields.has("diagnostic") &&
                    !page.fields.has("job") && (
                      <details className="technical" open>
                        <summary>接口实现目录（开发诊断）</summary>
                        <p>此目录记录代码合同，不代表来源已经接通。</p>
                        <InterfacesPage
                          interfaces={model.interfaces}
                          selected={invalidIdentity ? undefined : source}
                          route={page}
                          navigate={navigate}
                        />
                      </details>
                    )}
                  {(directory.busy || catalog.busy) && (
                    <p className="small" role="status">
                      正在读取当前范围…
                    </p>
                  )}
                  {pceEvidence.failure && (
                    <p role="status">PCE 持有与读取范围暂不可核实。</p>
                  )}
                  {catalog.failure && (
                    <div role="status">
                      持有与读取范围暂不可核实。
                      <Technical>{catalog.failure}</Technical>
                    </div>
                  )}
                </section>
              )}
            </>
          )}
          <footer>MDF 统一平台 · R5 产品流程审核候选</footer>
        </main>
      </div>
    </div>
  );
}
