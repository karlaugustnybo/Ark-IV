from dataclasses import dataclass, field

from backend.coverage_profiles import ProfileId


@dataclass
class HealthResponse:
    status: str
    database: str
    tiles: str


@dataclass
class StatsResponse:
    total: int
    critically_endangered: int
    edge_species: int
    needs_dna_sampling: int
    res3_cells: int
    res7_cells: int


@dataclass
class SpeciesRow:
    # ARK species ID (redesign §4); stable across IUCN releases for an unchanged concept.
    ark_id: int
    iucn_sis_id: str | None
    iucn_assessment_id: str | None
    gbif_taxon_id: str | None
    goat_taxon_id: str | None
    species_name: str
    family: str
    redlist_category: str
    threat_score: float
    dna_level: str
    priority: float | None
    metadata_status: str = "assessed"
    spatial_redlist_category: str | None = None
    iucn_assessment_latest: bool | None = None
    gap_myr: float | None = None
    # Marginal gap assuming the species is unsequenced; set for every species
    # with a tree placement, including those withheld from `gap_myr`.
    gap_upper_myr: float | None = None
    # Fair share of the uncovered branches above the species, split among the
    # placed non-extinct species below each branch (the map's gap layer term).
    gap_share_upper_myr: float | None = None
    edge2_myr_median: float | None = None
    edge2_myr_p025: float | None = None
    edge2_myr_p975: float | None = None
    # Null when a gap is scored; otherwise why branch-length priority is absent:
    # unavailable_tree_identity, no_ncbi_taxon (no NCBI record to check),
    # unsafe_genomic_identity (an ambiguous NCBI link), baseline_incomplete
    # (gap is an upper bound) or not_loaded (no phylogenetic generation row).
    phylogenetic_status: str | None = None
    # Distinct mapped resolution-7 cells worldwide; null without a loaded range.
    range_cells: int | None = None
    # True when the denominator is undercounted (partial coverage or missing
    # HydroBASINS geometry), so range-rarity priority is an upper bound.
    range_incomplete: bool | None = None
    # Every mapped cell comes from IUCN point records only; null when the
    # membership generation retained no source support.
    range_point_only: bool | None = None


@dataclass
class SpeciesPage:
    rows: list[SpeciesRow] = field(default_factory=list)
    page: int = 1
    total_pages: int = 1
    total: int = 0
    suggested: bool = False


@dataclass
class SpeciesSuggestion:
    ark_id: int
    species_name: str
    family: str


@dataclass
class SpeciesSuggestions:
    rows: list[SpeciesSuggestion] = field(default_factory=list)
    suggested: bool = False


@dataclass
class SpeciesCellsResponse:
    ark_id: int
    species_name: str
    resolution: int
    cells: list[str] = field(default_factory=list)
    include_passage: bool = False
    passage_available: bool = False


@dataclass
class CellSpeciesRow:
    ark_id: int
    iucn_sis_id: str | None
    iucn_assessment_id: str | None
    gbif_taxon_id: str | None
    goat_taxon_id: str | None
    species_name: str
    family: str
    redlist_category: str
    dna_level: str
    metadata_status: str = "assessed"
    spatial_redlist_category: str | None = None
    iucn_assessment_latest: bool | None = None
    # p(category) × fair-share upper-bound gap: the species' term in the map's
    # phylogenetic-gap layer, so a cell's rows sum to its colour. Null without
    # a safe tree placement.
    gap_contribution_myr: float | None = None
    range_cells: int | None = None
    range_point_only: bool | None = None
    phylogenetic_status: str | None = None


@dataclass
class CellStats:
    total: int = 0
    CR: int = 0
    EN: int = 0
    VU: int = 0
    NT: int = 0
    DD: int = 0
    LC: int = 0
    missing_species_dna: int = 0
    missing_genus_dna: int = 0
    missing_family_dna: int = 0
    goat_data_deficient: int = 0


@dataclass
class CellBoundaryMembership:
    framework: str
    framework_name: str
    code: str
    name: str


@dataclass
class CellDetailsResponse:
    h3_index: str
    resolution: int
    boundaries: list[CellBoundaryMembership] = field(default_factory=list)
    species: list[CellSpeciesRow] = field(default_factory=list)
    stats: CellStats | None = field(default_factory=CellStats)
    species_data_unavailable: bool = False


@dataclass
class CoverageProfile:
    id: ProfileId
    label: str
    available: bool


@dataclass
class CoverageProfilesResponse:
    selected: ProfileId
    profiles: list[CoverageProfile]
