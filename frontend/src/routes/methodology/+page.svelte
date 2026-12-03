<svelte:head>
  <title>Methodology · Ark-IV</title>
  <meta
    name="description"
    content="How Ark-IV constructs potential mapped occurrence and configurable genome-sampling priority from IUCN and GoaT data."
  />
</svelte:head>

<main class="main-content">
  <div class="tutorial-container methodology-page">
    <header class="tutorial-header">
      <p class="about-kicker">Methods, assumptions &amp; provenance</p>
      <h1>Methodology</h1>
      <p class="tutorial-intro">
        Ark-<i>IV</i> combines mapped species ranges, Red List assessments, and genome-project evidence
        to explore potential species richness and configurable genome-sampling priorities. It does not
        measure abundance, habitat suitability, local extinction probability, or the expected benefit
        of an intervention.
      </p>
    </header>

    <section class="tutorial-section">
      <div class="tutorial-subsection layout-single-column is-visible">
        <div class="about-content">
          <h2>Sources have distinct roles</h2>
          <p>
            No single dataset supplies a complete conservation priority. Source identifiers remain
            distinct, and data that are acquired are not necessarily used in the present analytical
            build.
          </p>
        </div>
        <ul class="source-ledger">
          <li>
            <span class="source-index">01</span>
            <div>
              <strong
                ><a href="https://www.iucnredlist.org/search" target="_blank" rel="noreferrer"
                  >IUCN Red List</a
                ></strong
              >
              <p>
                Stable SIS taxon and assessment IDs, scientific names, extinction-risk categories,
                habitat systems, range polygons, occurrence points, and species-to-basin
                relationships.
              </p>
            </div>
          </li>
          <li>
            <span class="source-index">02</span>
            <div>
              <strong
                ><a href="https://goat.genomehubs.org/" target="_blank" rel="noreferrer"
                  >Genomes on a Tree (GoaT) and NCBI Taxonomy</a
                ></strong
              >
              <p>
                Taxon identifiers, names, lineage, and sequencing-project evidence. Missing,
                inferred, in-progress, and completed evidence require different interpretations.
              </p>
            </div>
          </li>
          <li>
            <span class="source-index">03</span>
            <div>
              <strong
                ><a
                  href="https://www.gbif.org/dataset/d7dddbf4-2cf0-4f39-9b2a-bb099caae36c"
                  target="_blank"
                  rel="noreferrer">GBIF Backbone Taxonomy</a
                ></strong
              >
              <p>
                Occurrence records for the map's GBIF and combined views, linked to IUCN species by
                name. Legacy GBIF identifiers supply species-name hotlinks when a unique
                accepted-species match is available. Crosswalk screening also checks Catalogue of
                Life XR name concepts and retains the legacy GBIF comparison separately. Their
                identifiers stay in distinct namespaces; name agreement alone does not authorize
                genomic-data transfer.
              </p>
            </div>
          </li>
          <li>
            <span class="source-index">04</span>
            <div>
              <strong
                ><a
                  href="https://www.hydrosheds.org/products/hydrobasins"
                  target="_blank"
                  rel="noreferrer">HydroSHEDS HydroBASINS</a
                ></strong
              >
              <p>
                Versioned basin polygons joined to IUCN freshwater relationships by HYBAS_ID. They
                provide mapped distribution units, not point observations or habitat-suitability
                models.
              </p>
            </div>
          </li>
          <li>
            <span class="source-index">05</span>
            <div>
              <strong>Boundary frameworks</strong>
              <p>
                Natural Earth, Marine Regions, geoBoundaries, and RESOLVE supply filtering and
                location context. Boundary geometry is separate from species-range geometry.
              </p>
            </div>
          </li>
        </ul>
      </div>
      <div class="section-divider"><span>#</span></div>
    </section>

    <section class="tutorial-section">
      <div class="tutorial-subsection layout-single-column is-visible">
        <div class="about-content">
          <h2>How a species record moves through Ark-IV</h2>
          <p>
            The IUCN SIS taxon ID remains the stable application key. Exact source identifiers are
            attached without treating different taxonomic concepts as interchangeable.
          </p>
        </div>
        <ol class="data-flow">
          <li>
            <span>1</span>
            <div>
              <strong>Select eligible IUCN records</strong>
              <p>
                Keep extant or possibly extinct, native/reintroduced/assisted-colonisation records
                in the accepted resident, breeding, non-breeding, or uncertain seasons.
              </p>
            </div>
          </li>
          <li>
            <span>2</span>
            <div>
              <strong>Preserve taxon identity</strong>
              <p>
                Use the IUCN SIS taxon ID as the application key and attach a reviewed GoaT/NCBI
                match where supported. A reference link is separate from permission to transfer
                species-level traits. Retired NCBI IDs, incompatible current ranks, kingdom
                contradictions, and conflicting direct SIS evidence block acceptance. A separate
                GBIF taxon ID may supply an outbound hotlink.
              </p>
            </div>
          </li>
          <li>
            <span>3</span>
            <div>
              <strong>Build spatial membership</strong>
              <p>
                Add a species when an eligible polygon or basin touches a resolution-7 H3 cell, or
                when an eligible point falls inside it. Collapse duplicate species/cell pairs.
              </p>
            </div>
          </li>
          <li>
            <span>4</span>
            <div>
              <strong>Evaluate genomic representation</strong>
              <p>
                Reduce qualifying GoaT evidence to mutually exclusive species, genus, family,
                sampled, or data-deficient buckets, then aggregate the configured score.
              </p>
            </div>
          </li>
        </ol>
        <aside class="deficiency-note" aria-labelledby="spatial-meaning">
          <h3 id="spatial-meaning">What a map cell means</h3>
          <div class="definition-grid">
            <div>
              <span class="definition-source">Included</span><strong
                >Potential mapped occurrence</strong
              >
              <p>
                A species is counted once when at least one eligible source supplies cell
                membership. This is not proof that it occupies the entire hexagon.
              </p>
            </div>
            <div>
              <span class="definition-source">Absent</span><strong
                >No eligible coverage produced</strong
              >
              <p>
                Absence from the output is not an observed biological absence. Source coverage and
                reporting are uneven.
              </p>
            </div>
          </div>
        </aside>
      </div>
      <div class="section-divider"><span>#</span></div>
    </section>

    <section class="tutorial-section">
      <div class="tutorial-subsection layout-single-column is-visible">
        <div class="about-content">
          <h2>Ranges and occurrence records</h2>
          <p>
            When a data build includes GBIF views, a source button beside the system tabs cycles
            IUCN ranges, GBIF records, and both combined. A GBIF view counts a species in a cell
            when at least one filtered record falls inside it. Records GBIF marks as introduced,
            invasive, naturalised or managed are left out, because IUCN ranges default to native
            origin. Birds are excluded from every view for now.
          </p>
          <p>
            A GBIF species links to an IUCN species by exact binomial within a kingdom, or by a
            species-rank synonym in the Catalogue of Life XR whose accepted taxon is the GBIF
            species. A link is kept only when it is one-to-one; unmatched and ambiguous names stay
            unmapped, and species without an IUCN range do not appear.
          </p>
        </div>
      </div>
      <div class="section-divider"><span>#</span></div>
    </section>

    <section class="tutorial-section">
      <div class="tutorial-subsection layout-single-column is-visible">
        <div class="about-content">
          <h2>What counts as qualifying DNA evidence?</h2>
          <p>
            The current predicate is deliberately broad: it can indicate an acquired sample, work in
            progress, a reported standard, or a qualifying assembly. These are different
            achievements, so “represented” does not necessarily mean that a completed, usable
            reference genome exists.
          </p>
        </div>
        <div class="tutorial-table-wrapper about-table-wrapper">
          <table class="tutorial-table about-table">
            <thead><tr><th>Order</th><th>Evidence rule</th><th>DNA evidence</th></tr></thead><tbody>
              <tr
                ><td>1</td><td
                  >GoaT reports a non-empty <code>sample_acquired</code> or <code>in_progress</code> value</td
                ><td><strong>Present</strong></td></tr
              >
              <tr
                ><td>2</td><td
                  >A safely linked record reports a non-empty <code>ebp_standard_criteria</code> value</td
                ><td><strong>Present</strong></td></tr
              >
              <tr
                ><td>3</td><td
                  >A safely linked chromosome/complete-genome assembly has BUSCO completeness ≥ 90%</td
                ><td><strong>Present</strong></td></tr
              >
              <tr
                ><td>4</td><td>No rule above is satisfied</td><td
                  ><strong>Not established</strong></td
                ></tr
              >
            </tbody>
          </table>
        </div>
        <p class="about-method-note">
          Resampling markers and sequencing status do not currently alter this predicate. Unresolved
          or withheld taxonomic matches can also leave species-level evidence unestablished; this
          does not prove biological absence of DNA or sequencing work.
        </p>
      </div>
      <div class="section-divider"><span>#</span></div>
    </section>

    <section class="tutorial-section">
      <div class="tutorial-subsection layout-single-column is-visible">
        <div class="about-content">
          <h2>How the DNA gap is selected</h2>
          <p>
            Each species receives one mutually exclusive DNA-gap category. The first matching
            condition wins, so bucket scoring applies exactly one DNA weight per species. The main
            species table also offers the branch-length measure described below.
          </p>
        </div>
        <div class="tutorial-table-wrapper about-table-wrapper">
          <table class="tutorial-table about-table">
            <thead><tr><th>Order</th><th>Condition</th><th>DNA gap</th><th>Default</th></tr></thead
            ><tbody>
              <tr
                ><td>1</td><td>No populated GoaT taxon match</td><td
                  ><span class="method-pill method-gdd">GoaT Data Deficient</span></td
                ><td>4.0</td></tr
              >
              <tr
                ><td>2</td><td>No DNA evidence in the family</td><td
                  ><span class="method-pill method-family">Missing Family</span></td
                ><td>4.0</td></tr
              >
              <tr
                ><td>3</td><td>Family covered, but no evidence in the genus</td><td
                  ><span class="method-pill method-genus">Missing Genus</span></td
                ><td>3.0</td></tr
              >
              <tr
                ><td>4</td><td>Genus covered, but no evidence for the species</td><td
                  ><span class="method-pill method-species">Missing Species</span></td
                ><td>2.0</td></tr
              >
              <tr
                ><td>5</td><td>Species-level evidence is present</td><td
                  ><span class="method-pill method-sampled">Already Sampled</span></td
                ><td>0.0</td></tr
              >
            </tbody>
          </table>
        </div>
        <aside class="deficiency-note" aria-labelledby="two-deficiencies">
          <h3 id="two-deficiencies">Two kinds of “data deficient”</h3>
          <div class="definition-grid">
            <div>
              <span class="definition-source">IUCN</span><strong>Data Deficient</strong>
              <p>
                There is not enough conservation information to assess extinction risk. This affects
                the threat side of the score.
              </p>
            </div>
            <div>
              <span class="definition-source">GoaT</span><strong>Data Deficient</strong>
              <p>
                Ark-IV could not find a populated GoaT taxon match. This affects the DNA-gap side
                and is not a claim that DNA is confirmed absent.
              </p>
            </div>
          </div>
        </aside>
      </div>
      <div class="section-divider"><span>#</span></div>
    </section>

    <section class="tutorial-section">
      <div class="tutorial-subsection layout-single-column is-visible">
        <div class="about-content">
          <h2>How bucket priority is calculated</h2>
          <p class="formula-line">
            <span>Species priority</span><b>=</b><span>IUCN weight</span><b>×</b><span
              >DNA-gap weight</span
            >
          </p>
          <p>
            Choose “Custom weights” to use this bucket score on the map and in the species table;
            the cell-detail species list always uses it. A cell’s priority is the sum across its
            distinct included species. The normalized view divides that sum by richness, producing
            mean included-species priority—not area-normalized priority. Weights are adjustable
            heuristics, not extinction probabilities or an empirically validated allocation model.
          </p>
        </div>
        <div class="score-table-grid">
          <div class="tutorial-table-wrapper about-table-wrapper">
            <table class="tutorial-table about-table">
              <thead><tr><th>IUCN category</th><th>Default</th></tr></thead><tbody
                ><tr><td>Critically Endangered</td><td>4.0</td></tr><tr
                  ><td>Endangered</td><td>3.0</td></tr
                ><tr><td>Vulnerable</td><td>2.0</td></tr><tr
                  ><td>Near Threatened</td><td>1.0</td></tr
                ><tr><td>Data Deficient</td><td>2.0</td></tr><tr
                  ><td>Least Concern</td><td>0.1</td></tr
                ></tbody
              >
            </table>
          </div>
          <div class="tutorial-table-wrapper about-table-wrapper">
            <table class="tutorial-table about-table">
              <thead><tr><th>DNA gap</th><th>Default</th></tr></thead><tbody
                ><tr><td>GoaT Data Deficient</td><td>4.0</td></tr><tr
                  ><td>Missing Family</td><td>4.0</td></tr
                ><tr><td>Missing Genus</td><td>3.0</td></tr><tr
                  ><td>Missing Species</td><td>2.0</td></tr
                ><tr><td>Already Sampled</td><td>0.0</td></tr></tbody
              >
            </table>
          </div>
        </div>
      </div>
      <div class="section-divider"><span>#</span></div>
    </section>

    <section class="tutorial-section">
      <div class="tutorial-subsection layout-single-column is-visible">
        <div class="about-content">
          <h2>Phylogenetic gap on the map and in the table</h2>
          <p>
            The map and the species table default to the phylogenetic gap: the millions of years of
            evolutionary history on a dated tree of life that sequencing a species would add to what
            is already represented under the DNA-evidence rule above. That baseline includes samples
            and work in progress, so the gap depends on the evidence rule and does not describe
            completed reference genomes alone.
          </p>
          <p class="formula-line">
            <span>Expected loss</span><b>=</b><span>Extinction probability</span><b>×</b><span
              >Unsequenced Myr</span
            >
          </p>
          <p>
            Extinction probabilities are the EDGE2 medians per Red List category (CR 0.97, EN 0.49,
            VU 0.24, NT 0.13, LC 0.06; Data Deficient takes the pooled 0.23). Weight controls do not
            change these probabilities.
          </p>
          <p>
            Each species takes a fair share of the unsequenced branches above it: a branch is split
            evenly among the species below it, so a shared stem counts once. A map cell sums its
            species' shares, and the species table ranks the same shares, so a species' row is its
            term in the cell colour. Species without a tree placement add nothing, so a low cell can
            mean missing evidence as well as a small gap. <strong>Range rarity</strong> divides each species'
            share by its number of mapped cells, so small ranges weigh more; species mapped only from
            points are left out, because points understate a range.
          </p>
        </div>
        <aside class="deficiency-note" aria-labelledby="gap-bounds">
          <h3 id="gap-bounds">Scored gaps and upper bounds</h3>
          <div class="definition-grid">
            <div>
              <span class="definition-source">Scored</span><strong>Stored gap</strong>
              <p>
                A usable scored gap requires a safe tree and genomic identity and a complete local
                baseline. In the 25 October build, 41% of 115,408 mapped species lacked one. Most
                withheld species simply have no NCBI taxonomy record, which usually means no
                sequence data but can also hide a synonym. Withheld species with a tree placement
                are ranked at their upper bound, marked ≤; species without a placement stay
                unscored.
              </p>
            </div>
            <div>
              <span class="definition-source">Upper bound</span><strong>Marginal gap</strong>
              <p>
                Every species placed on the tree, withheld or not, assumed unsequenced unless it is
                itself represented. It answers “what does sequencing only this species gain?” and
                can only overstate the gap. Choose “Sequencing gain” in the table to rank by it;
                switch off “Include withheld species” there to rank stored gaps only.
              </p>
            </div>
          </div>
        </aside>
        <p class="about-method-note">
          Marginal gaps cannot be added up: sister species share their unsequenced stem, so a sum
          counts it once per sister (about 4.5× the true total). The map therefore sums fair shares,
          built from the same upper-bound placements, so it can overstate a cell's gap but never
          counts a branch twice. Missing values stay unscored.
        </p>
      </div>
      <div class="section-divider"><span>#</span></div>
    </section>

    <section class="tutorial-section">
      <div class="tutorial-subsection layout-single-column is-visible">
        <div class="about-content">
          <h2>Licences and credits</h2>
          <p>
            Ark-IV application code is available under the <a
              href="https://github.com/karlaugustnybo/DIKUs-Ark/blob/main/LICENSE"
              target="_blank"
              rel="noreferrer">repository licence</a
            >. That code licence does not grant permission to redistribute a dataset. The public
            code release excludes IUCN rows, global distributions, and generated serving databases.
          </p>
        </div>
        <ul class="source-ledger">
          <li>
            <span class="source-index">IUCN</span>
            <div>
              <strong>IUCN 2026, Red List version 2026-1</strong>
              <p>
                Used under the <a
                  href="https://www.iucnredlist.org/terms/terms-of-use"
                  target="_blank"
                  rel="noreferrer">IUCN Red List Terms of Use</a
                >; raw, tabular, and spatial data are not bundled. Browser-delivered derivatives and
                APIs require a separate publication review.
              </p>
            </div>
          </li>
          <li>
            <span class="source-index">HYDRO</span>
            <div>
              <strong
                ><a
                  href="https://www.hydrosheds.org/products/hydrobasins"
                  target="_blank"
                  rel="noreferrer">HydroBASINS v1c</a
                ></strong
              >
              <p>
                Standard level 1–12 basin geometry from HydroSHEDS. Provider terms and attribution
                apply to basin-derived products.
              </p>
            </div>
          </li>
          <li>
            <span class="source-index">GBIF</span>
            <div>
              <strong
                ><a href="https://doi.org/10.15468/39omei" target="_blank" rel="noreferrer"
                  >GBIF Backbone Taxonomy (2023)</a
                ></strong
              >
              <p>
                Used to provide outbound species-record hotlinks. CC BY 4.0; accessed 26 August
                2026.
              </p>
            </div>
          </li>
          <li>
            <span class="source-index">MAP</span>
            <div>
              <strong>Boundary and basemap sources</strong>
              <p>
                <a
                  href="https://www.naturalearthdata.com/about/terms-of-use/"
                  target="_blank"
                  rel="noreferrer">Natural Earth</a
                >
                (public domain),
                <a href="https://www.geoboundaries.org/api.html" target="_blank" rel="noreferrer"
                  >geoBoundaries gbOpen</a
                >
                and
                <a href="https://ecoregions.appspot.com/" target="_blank" rel="noreferrer"
                  >RESOLVE Ecoregions 2017</a
                >
                (CC BY 4.0), and
                <a href="https://www.marineregions.org/sources.php" target="_blank" rel="noreferrer"
                  >Marine Regions World EEZ v12</a
                > (CC BY 4.0). The basemap retains © OpenFreeMap © OpenMapTiles © OpenStreetMap contributors
                in-map attribution.
              </p>
            </div>
          </li>
        </ul>
      </div>
      <div class="section-divider"><span>#</span></div>
    </section>

    <section class="tutorial-section layout-single-column about-notes">
      <div class="about-content">
        <h2>Interpretation and validation</h2>
        <p>
          This page summarizes implemented behavior and open scientific assumptions; it is not a
          claim of independent biological validation.
        </p>
      </div>
      <dl class="method-notes">
        <div>
          <dt>Taxonomy</dt>
          <dd>
            IUCN taxon IDs stay primary. GoaT/NCBI identifiers support the genomic-data match. COL
            XR concept conflicts withhold trait transfer, and old-only IUCN identities remain
            withheld until their absence from the current catalogue is reconciled. OTT and tree
            links have separate identity checks and never grant genomic-transfer permission.
            Unresolved accepted identifiers remain absent.
          </dd>
        </div>
        <div>
          <dt>Taxon identity</dt>
          <dd>
            Ark-IV never deduplicates distinct IUCN taxa by a shared NCBI concept; this avoids
            silently collapsing splits and lumps. When a screened crosswalk is registered, the
            rebuild pipeline selects it with its source snapshots and receipts. Changed source
            content requires re-screening; acquiring data does not immediately change the map.
          </dd>
        </div>
        <div>
          <dt>Search</dt>
          <dd>
            Species and family matching treats input as ordinary text, ignores case and accents,
            ranks exact and prefix matches first, and tolerates minor misspellings.
          </dd>
        </div>
        <div>
          <dt>System classification</dt>
          <dd>
            IUCN classifies species as terrestrial, freshwater, marine, or a combination. Counts can
            overlap across systems and must not be added to reconstruct the all-system total; labels
            do not geographically mask a range to habitat.
          </dd>
        </div>
        <div>
          <dt>Spatial evidence</dt>
          <dd>
            A displayed membership can come from an eligible range polygon, a point’s containing
            fine cell, or an IUCN-to-HydroBASINS relationship. Duplicate memberships are collapsed,
            so the map does not show observation counts or distinguish evidence type in the current
            serving generation.
          </dd>
        </div>
        <div>
          <dt>Range edges</dt>
          <dd>
            A range counts in every cell it touches. Requiring the cell centre or 10–25% of the cell
            inside the range would drop most single-cell ranges, while large ranges change by about
            1–2% in the measured sample. Across six study windows, rank correlations ranged from
            0.73 to 0.997, while top-1% overlap was only 0.05–0.75. Even the small 0.01° boundary
            simplification shifts that tail. Interpret top-5–10% sets and robustness alongside
            ranks.
          </dd>
        </div>
        <div>
          <dt>Boundary filters</dt>
          <dd>
            Filters operate on cell memberships. A species range and a boundary can touch different
            parts of the same cell, especially at coarse resolution, so results are species
            associated with selected cells—not confirmed jurisdiction occurrences.
          </dd>
        </div>
        <div>
          <dt>Map colour</dt>
          <dd>
            Colour domains can vary with resolution, filters, weights, and loaded cells. A colour is
            not an absolute cross-region rank; compare the numeric score and domain.
          </dd>
        </div>
        <div>
          <dt>Robustness</dt>
          <dd>
            In the 25 October snapshot study, 73% of the bucket score’s top-5% coarse cells stay in
            the top 5% under at least 95% of 144 specifications without range rarity (Data Deficient
            weight, DNA measure, taxonomy-transfer eligibility, assessment window). These are half
            of a 288-specification study; range rarity changes the hotspots far more. Geometry and
            independently measured crosswalk accuracy are outside this grid. See the
            <a href="/research/hotspot-robustness">hotspot robustness study</a>.
          </dd>
        </div>
        <div>
          <dt>Validation status</dt>
          <dd>
            Tests and receipts check implemented behavior, reconciliation, and provenance. They
            cannot prove biological accuracy, catch every wrong taxonomic match, or validate the
            default weights. Crosswalk coverage and transfer eligibility are not accuracy estimates;
            independent biological adjudication remains necessary.
          </dd>
        </div>
        <div>
          <dt>Terms and citation</dt>
          <dd>
            Source links do not replace dataset-specific terms. IUCN data use is restricted to
            permitted non-commercial conservation, education, and research use; downstream releases
            must retain current source citations and licensing notices.
          </dd>
        </div>
      </dl>
    </section>
  </div>
</main>
