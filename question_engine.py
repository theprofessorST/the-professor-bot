import os
import re
import json
import random
import logging
import asyncio
from typing import Any, Dict, List, Optional, Set, Tuple
from pydantic import BaseModel, Field
from google import genai
from google.genai import types

logger = logging.getLogger("professor_q_engine")

GENERATOR_MODEL = os.getenv("GEMINI_GENERATOR_MODEL", "gemini-3.5-flash-lite")
REVIEWER_MODEL = os.getenv("GEMINI_REVIEWER_MODEL", "gemini-3.5-flash-lite")
MAX_PDF_BYTES = int(os.getenv("MAX_PDF_BYTES", str(25 * 1024 * 1024)))
DEFAULT_BATCH_SIZE = int(os.getenv("BATCH_SIZE", "8"))
MAX_BATCH_SIZE = int(os.getenv("MAX_BATCH_SIZE", "20"))
RATE_LIMIT_DELAY_SEC = float(os.getenv("ENGINE_DELAY", "1.5"))

SUBJECTS_BY_CATEGORY = {
    "Civil": [
        "Building Materials",
        "Concrete Technology",
        "Strength of Materials",
        "Structural Analysis",
        "RCC Structures",
        "Steel Structures",
        "Soil Mechanics",
        "Fluid Mechanics",
        "Hydrology",
        "Irrigation Engineering",
        "Surveying",
        "Transportation Engineering",
        "Environmental Engineering",
        "Estimating & Costing",
        "Construction Management",
        "Engineering Mechanics",
        "AutoCAD & Drawing",
    ],
    "Non-Tech": [
        "Computer Knowledge",
        "UP General Knowledge",
        "UP Current Affairs",
        "General Studies",
    ],
}

# Deep syllabus sub-topics rotated per batch to force exam-trap variety and eliminate repetition
SUBJECT_SUBTOPICS: Dict[str, List[str]] = {
    "Building Materials": [
        "Bogue's compounds (C3S/C2S/C3A/C4AF) hydration heat & sulphate resistance",
        "Special cements (PPC, PSC, Rapid Hardening, Low Heat, High Alumina) IS codes",
        "Cement field & lab tests (Le-Chatelier, Autoclave, Blaine air permeability, IS 4031)",
        "Brick defects (bloating, chuffs, efflorescence classes IS 3495, water absorption classes)",
        "Timber defects (shakes, knots, rind galls, dry/wet rot) & seasoning/preservation",
        "Lime classifications (IS 712 Class A-F), fat vs hydraulic lime & mortar grades (IS 2250)",
        "Paints, varnishes, distempers (vehicles, driers, extenders, paint defects)",
        "Building stones (igneous/sedimentary/metamorphic traps, Brard/Smith/attrition tests)",
        "Bitumen vs tar grades, penetration/ductility/softening point/flash point tests",
    ],
    "Concrete Technology": [
        "Abrams w/c ratio law, Powers gel-space ratio & capillary porosity",
        "Workability tests (Slump, Compaction Factor, Vee-Bee, Flow table) & exact ranges",
        "Chemical & mineral admixtures (superplasticizers, retarders, fly ash, silica fume, GGBS)",
        "Durability, sulphate attack, alkali-silica reaction, carbonation & IS 456 exposure tables",
        "Creep & shrinkage mechanisms, factors affecting creep coefficient (IS 456)",
        "Non-destructive testing (Rebound Hammer IS 13311-2, UPV pulse velocity grading)",
        "IS 10262 concrete mix design, target mean strength (fck + 1.65s) & acceptance criteria",
        "Segregation, bleeding, laitance, hot/cold weather concreting & maturity concept",
    ],
    "Strength of Materials": [
        "Principal stresses, maximum shear stress & Mohr's circle special cases (pure shear/hydrostatic)",
        "Theories of elastic failure (Rankine, Tresca, Von Mises, Beltrami-Haigh) for ductile vs brittle",
        "SFD & BMD traps (point of contraflexure, overhanging beams, UVL, internal hinge)",
        "Shear stress distribution & max/avg ratios (rectangular, circular, triangular, I & T sections)",
        "Torsion of hollow vs solid shafts, equivalent bending/twisting moments & helical springs",
        "Column buckling (Euler vs Rankine, effective length end conditions, core/kern of section)",
        "Deflection of beams (Macaulay, Moment-Area, Conjugate beam, Castigliano's theorem)",
        "Thin & thick cylinders/spheres (hoop/longitudinal/volumetric strain, Lame's equations)",
        "Elastic constants (E, G, K, mu) tricky inter-relationships & thermal stresses in composite bars",
    ],
    "Structural Analysis": [
        "Static & kinematic indeterminacy (Ds & Dk) of 2D/3D frames, trusses & internal hinges",
        "Influence Line Diagrams (ILD), Muller-Breslau principle & absolute max BM under rolling loads",
        "Three-hinged, two-hinged & fixed arches, Eddy's theorem & rib shortening/temperature effect",
        "Slope-deflection equations & Moment Distribution Method (stiffness, carry-over, distribution factors)",
        "Matrix methods (flexibility vs stiffness matrix properties, static/kinematic redundancy)",
        "Determinate & indeterminate truss analysis, zero-force members & lack of fit/temperature stresses",
        "Cables, suspension bridges with 3-hinged stiffening girders & tension/dip formulas",
        "Strain energy methods, Maxwell-Betti reciprocal theorem & Unit Load Method",
    ],
    "RCC Structures": [
        "IS 456 LSM stress block (0.36 fck, 0.42 xu, xu,max/d for Fe250/Fe415/Fe500/Fe550)",
        "Singly vs doubly reinforced sections & effective flange width of T/L-beams (IS 456 Cl 23.1.2)",
        "Shear design (tau_v, tau_c, tau_c,max, min shear reinforcement, bent-up bars, critical section)",
        "Torsion in beams (IS 456 Cl 41 equivalent shear Ve & equivalent bending moment Me1/Me2)",
        "Bond, development length (Ld), anchorage value of hooks/bends & lap splice rules",
        "One-way & two-way slabs (span/depth modification factors, torsional reinforcement at corners)",
        "Short vs slender columns, minimum eccentricity, helical reinforcement & interaction curves",
        "Isolated/combined footings (one-way vs two-way punching shear critical sections, transfer of load)",
        "Prestressed concrete (pre vs post-tensioning, elastic/creep/shrinkage/friction/anchorage losses)",
    ],
    "Steel Structures": [
        "IS 800:2007 partial safety factors (gamma_m0, gamma_m1, gamma_mb) & plastic/compact/semi-compact sections",
        "Bolted & riveted connections (bearing/HSFG bolts, pitch/gauge/edge distance, prying action)",
        "Eccentric connections (in-plane bracket vs out-of-plane bracket tension+shear interaction)",
        "Welded connections (fillet weld size min/max, effective throat, intermittent/slot welds, IS 816)",
        "Tension members (net section rupture, shear lag, lug angles, block shear failure)",
        "Compression members (buckling classes a/b/c/d, slenderness limits, lacing vs battening rules IS 800)",
        "Flexural members, laterally restrained vs unrestrained beams, web buckling & web crippling",
        "Plate girders (economical depth, vertical/horizontal/bearing stiffeners, tension field action)",
        "Plastic analysis (shape factors for rect/circle/diamond/I-section, static/kinematic theorems, collapse load)",
    ],
    "Soil Mechanics": [
        "3-phase soil weight-volume derivations (e, n, S, w, G, gamma_d, gamma_sat, gamma_sub)",
        "Index properties (Atterberg limits, Ip, IL, IC, toughness, sensitivity, thixotropy, activity)",
        "IS soil classification (A-line equation, Cu/Cc criteria, dual symbols GW-GM, CH/CL/MH)",
        "Permeability (constant/falling head, stratified kH vs kV) & seepage/quick sand/exit gradient",
        "Effective stress under capillary rise, upward/downward seepage & frost heave",
        "Consolidation (Terzaghi Tv vs U%, Cc, mv, av, Cv, OCR, pre-consolidation pressure, secondary)",
        "Shear strength (Mohr-Coulomb, UU/CU/CD tests, Skempton A & B pore pressure parameters, dilatancy)",
        "Earth pressure (Rankine vs Coulomb, active/passive/at-rest, tension crack depth, submerged backfill)",
        "Shallow foundations (Terzaghi/Skempton/Meyerhof/IS 6403 bearing capacity, water table correction, SPT)",
        "Deep foundations (pile group efficiency, Converse-Labarre, negative skin friction, under-reamed piles)",
    ],
    "Fluid Mechanics": [
        "Fluid properties (Newtonian/Bingham/pseudoplastic/dilatant, surface tension, capillarity, bulk modulus)",
        "Pressure measurement (differential/inverted U-tube manometers) & hydrostatic force on curved surfaces",
        "Buoyancy, metacentric height (GM = I/V - BG), oscillation time period & submerged body stability",
        "Fluid kinematics (continuity, stream function psi, velocity potential phi, vorticity, convective accel.)",
        "Fluid dynamics (Euler, Bernoulli, Pitot tube, Venturimeter, Orifice/Mouthpiece, Notches/Weirs)",
        "Laminar flow (Hagen-Poiseuille, Couette, Darcy friction factor f = 64/Re, Stokes law)",
        "Turbulent flow in pipes (Darcy-Weisbach, Chezy, Nikuradse rough/smooth, pipe series/parallel, water hammer)",
        "Boundary layer theory (laminar/turbulent thickness, displacement/momentum thickness, separation)",
        "Open channel flow (most economical sections, specific energy, Froude number, hydraulic jump, GVF M/S/C curves)",
        "Hydraulic machines & dimensional analysis (Buckingham Pi, Reynolds/Froude/Mach, Pelton/Francis/Kaplan, specific speed)",
    ],
    "Hydrology": [
        "Rain gauge network (IS 4987 optimum number of gauges, missing data normal ratio, double mass curve)",
        "Mean precipitation (Arithmetic, Thiessen polygon, Isohyetal) & DAD/IDF curves",
        "Evaporation (Class A pan, Dalton/Meyer/Penman) & evapotranspiration (Blaney-Criddle, Lysimeter)",
        "Infiltration indices (phi-index vs W-index numerical traps, Horton's equation, infiltrometers)",
        "Hydrographs (Unit hydrograph assumptions, S-curve technique, IUH, baseflow separation)",
        "Flood routing (Muskingum method K & x parameters, storage-discharge, attenuation & lag)",
        "Flood frequency analysis (Gumbel's extreme value, Weibull plotting position, return period risk/reliability)",
        "Groundwater hydrology (aquifer/aquitard/aquiclude, Darcy velocity vs seepage velocity, Thiem/Dupuit, specific yield)",
    ],
    "Irrigation Engineering": [
        "Soil-water-plant relations (FC, PWP, hygroscopic, RAM, irrigation efficiencies, leaching requirement)",
        "Crop water requirements (Duty-Delta-Base period numerical traps, Kor watering, Kor depth, GCA/CCA)",
        "Alluvial channel design (Kennedy's critical velocity ratio m vs Lacey's silt factor f, wetted perimeter, slope)",
        "Canal lining, seepage losses, waterlogging causes/remedies & tile drainage spacing (Hooghoudt)",
        "Diversion headworks (Bligh's creep theory, Lane's weighted creep, Khosla's method of independent variables & exit gradient)",
        "Gravity dams (forces, elementary profile, middle-third rule, limiting height, shear friction factor, galleries)",
        "Spillways (Ogee, Chute, Syphon, Shaft) & hydraulic jump stilling basins (USBR Types I-IV)",
        "Cross-drainage works (Aqueduct vs Syphon Aqueduct vs Superpassage vs Canal Syphon vs Level Crossing)",
        "Canal regulation works (head/cross regulator, silt excluder vs ejector, Gibb's/Kennedy/Crump modules, canal falls)",
    ],
    "Surveying": [
        "Linear measurement & tape corrections (standardization, slope, temperature, pull, sag, MSL reduction)",
        "Compass surveying (WCB/QB, fore/back bearing, local attraction elimination, magnetic declination & dip)",
        "Levelling (curvature & refraction combined correction, reciprocal levelling, bubble tube sensitivity, collimation)",
        "Theodolite & traversing (consecutive/independent coordinates, closing error, Bowditch vs Transit rule, Omitted measurements)",
        "Tacheometry (stadia multiplying/additive constants, anallactic lens, inclined sights, subtense bar)",
        "Curves (degree of curve 20m/30m chord, tangent/long chord/apex/mid-ordinate, transition curve cubic parabola/spiral, vertical curves)",
        "Plane table surveying (radiation/intersection/resection, Three-point problem, Lehmann's rules, strength of fix)",
        "Contouring characteristics, areas/volumes (Simpson's 1/3 vs Trapezoidal rule, Prismoidal correction)",
        "Photogrammetry (relief displacement, scale of vertical photo, overlap, parallax) & Total Station/EDM/GPS errors",
    ],
    "Transportation Engineering": [
        "Highway geometric design (IRC 73, SSD/OSD/ISD, reaction time, superelevation e+f=V^2/127R, ruling/limiting gradients)",
        "Horizontal & vertical alignment (extra widening mechanical+psychological, setback distance, transition curve, summit/valley curve)",
        "Traffic engineering (spot vs space-mean speed, Greenshields q-k-v, PCU, Webster's optimum cycle, rotary capacity)",
        "Bituminous & aggregate tests (Los Angeles abrasion, impact, crushing, flakiness/elongation, Marshall mix voids VMA/VFB)",
        "Flexible pavement design (IRC 37, CBR, ESWL, VDF, MSA traffic calculation, Group Index method)",
        "Rigid pavement design (IRC 58, Westergaard wheel load/warping/frictional stresses, radius of relative stiffness, dowel/tie bars)",
        "Railway track geometry (BG/MG/NG, coning of wheels, rail creep, equilibrium cant, cant deficiency, negative superelevation)",
        "Railway components & turnouts (sleeper density, ballast cushion, crossing number N, lead length, points & crossings)",
        "Airport engineering (ICAO runway length corrections for elevation, temperature & effective gradient, wind rose)",
    ],
    "Environmental Engineering": [
        "Water demand fluctuations (Goodrich formula, fire demand Kuichling/Freeman/Buston) & population forecasting",
        "Drinking water quality standards (IS 10500:2012 acceptable vs permissible limits: turbidity, fluoride, nitrate, iron, hardness, pH)",
        "Sedimentation & coagulation (Stokes overflow rate, surface loading, jar test, alum/chlorinated copperas chemistry)",
        "Filtration (Slow vs Rapid sand filter rate, backwashing, negative head, air binding, mud balls, effective size D10/Cu)",
        "Disinfection (chlorine kinetics Chick's law, breakpoint chlorination, free vs combined chlorine, ozonation)",
        "Water softening & distribution (lime-soda, zeolite, Hardy Cross loop analysis, layouts dead-end/grid/ring)",
        "Sewerage design (self-cleansing velocity, partially full circular sewer hydraulic elements, crown corrosion)",
        "Wastewater characteristics (BOD5/ultimate BOD kinetics kT, COD/ThOD/TOC ratios, DO sag Streeter-Phelps)",
        "Sewage treatment units (grit chamber, ASP F/M ratio & SVI, trickling filter recirculation, UASB, oxidation pond, septic tank)",
        "Air & noise pollution (primary vs secondary pollutants, lapse rate ELR vs ALR, plume types looping/fanning/fumigating, dB addition)",
    ],
    "Estimating & Costing": [
        "IS 1200 measurement rules & exact deduction limits (brickwork, plastering, painting, formwork, DPC)",
        "Earthwork & road estimation (mid-sectional, mean-sectional, prismoidal formula, lead & lift standard values)",
        "Rate analysis (dry volume factors 1.54 concrete / 1.33 mortar, brick count 500/m³, task work outturn per mason)",
        "Bar bending schedule & reinforcement weight (d²/162 kg/m, hook/bend allowances, crank length 0.42D, stirrup length)",
        "Types of estimates (preliminary, plinth area, cube rate, detailed, revised >5%, supplementary, annual repair)",
        "Contracts & PWD accounts (EMD 2%, Security Deposit, Lumpsum/Item-rate/Cost-plus, MB, Muster Roll, Suspense/Imprest)",
        "Valuation (sinking fund coefficient, Year's Purchase, capitalized value, salvage vs scrap value, straight-line/declining depreciation)",
    ],
    "Construction Management": [
        "PERT network analysis (te = (to+4tm+tp)/6, variance, standard deviation, probability Z-score, beta distribution)",
        "CPM floats (Total Float, Free Float, Independent Float, Interfering Float relationships & slack)",
        "Time-cost optimization (direct vs indirect cost, crash cost slope, normal vs crash duration)",
        "Resource leveling vs resource smoothing & Line of Balance / Milestone / Gantt chart limitations",
        "Earthmoving & concreting equipment (dragline vs clamshell vs power shovel, sheepsfoot vs pneumatic rollers, scraper)",
        "Inventory control (ABC analysis, EOQ formula, safety stock) & construction site safety/quality standards",
    ],
    "Engineering Mechanics": [
        "Equilibrium of coplanar/non-coplanar forces, Lami's theorem, Varignon's theorem & couple properties",
        "Friction traps (limiting friction, angle of repose, ladder friction, wedge, flat belt T1/T2=e^(mu*theta), screw jack efficiency)",
        "Centroid & Moment of Inertia (composite areas, parallel/perpendicular axis theorems, radius of gyration, polar MI)",
        "Kinematics & kinetics (projectile range/height/angle, D'Alembert's principle, banking/centrifugal force)",
        "Work-energy theorem, impulse-momentum & direct/oblique impact (coefficient of restitution e, energy loss)",
        "Virtual work principle, simple lifting machines (MA, VR, efficiency, self-locking condition < 50%)",
    ],
    "AutoCAD & Drawing": [
        "Projections (1st angle vs 3rd angle orthographic symbols & view placement, auxiliary views)",
        "Isometric projection vs isometric view (0.816 scale factor, isometric axes 120 deg) & perspective views",
        "Engineering curves (eccentricity e<1, e=1, e>1, cycloid, epicycloid, involute, Archimedean spiral)",
        "IS 962 / SP 46 drawing sheet sizes (A0-A4), line types (hidden/center/cutting plane), RF & diagonal/vernier scales",
        "AutoCAD coordinate systems (Absolute X,Y vs Relative @X,Y vs Polar @L<A) & function keys (F1-F12: F3 OSNAP, F8 ORTHO, F9 SNAP)",
        "AutoCAD modify & productivity commands (OFFSET, FILLET, CHAMFER, TRIM/EXTEND, ARRAY, MIRROR, BLOCK vs WBLOCK, XREF, PURGE, OVERKILL)",
        "AutoCAD layers, properties & plotting (LAYISO/LAYUNISO, LTSCALE, MATCHPROP, DIMS, Model vs Paper space viewports)",
    ],
    "Computer Knowledge": [
        "CPU internals (ALU, Control Unit, Registers MAR/MDR/PC/IR, instruction cycle, pipelining, RISC vs CISC)",
        "Memory hierarchy (SRAM vs DRAM, L1/L2/L3 cache mapping, EEPROM/Flash, virtual memory & thrashing)",
        "Operating Systems (process states, CPU scheduling FCFS/SJF/RR, deadlock Coffman conditions, paging/segmentation)",
        "Computer Networks (OSI vs TCP/IP 7/4 layers, Hub/Switch/Router/Gateway layers, TCP vs UDP, well-known ports 21/22/25/53/80/443)",
        "IP addressing & subnetting (IPv4 classes A-E, private IP ranges, CIDR/subnet mask, IPv6 128-bit, DNS/DHCP/ARP)",
        "DBMS & SQL (Primary/Candidate/Foreign/Super keys, Normalization 1NF/2NF/3NF/BCNF, ACID properties, SQL DDL/DML/DCL/JOINs)",
        "MS Excel tricky formulas & references ($A$1 absolute vs mixed, VLOOKUP/XLOOKUP, INDEX-MATCH, COUNT/COUNTA/COUNTIF, Pivot Table, shortcuts)",
        "MS Word & PowerPoint advanced shortcuts (Mail Merge, Ctrl+Shift combos, Slide Master, file extensions .docx/.xlsx/.pptx)",
        "Number systems & digital logic (Binary/Octal/Hex conversion, 2's complement, De Morgan's law, NAND/NOR universal gates, ASCII/Unicode)",
        "Cybersecurity & Internet (Symmetric vs Asymmetric encryption, Digital Signature, Firewall, Phishing/Ransomware/Trojan/Worm, HTTPS/SSL/TLS)",
    ],
    "UP General Knowledge": [
        "UP Geography (bordering states/Nepal districts, Bhabar/Terai/Ganga plain/Bundelkhand plateau, highest/lowest rainfall)",
        "UP Rivers, Canals & Dams (Ganga/Yamuna/Gomti/Ghaghara/Betwa/Ken/Son confluences, Matatila/Rihand/Rajghat, Ramsar wetlands)",
        "UP Census 2011 deep traps (highest/lowest literacy, sex ratio, density, SC/ST population %, decadal growth districts)",
        "UP ODOP (One District One Product) & GI Tags (Bhadohi, Moradabad, Firozabad, Kannauj, Aligarh, Varanasi, Gorakhpur, Saharanpur)",
        "UP History (Mahajanapadas in UP, Buddhist/Jain sites, 1857 revolt leaders & centers, Nawabs of Awadh, architectural monuments)",
        "UP Polity & Administration (Vidhan Sabha/Parishad seats, Allahabad High Court bench, Panchayati Raj, divisions/mandals, first CM/Governor)",
        "UP Economy, Agriculture & Minerals (agro-climatic zones, major crops rank, Sonbhadra/Lalitpur/Banda minerals, industrial estates)",
        "UP Wildlife & Culture (Dudhwa/Pilibhit/Ranipur Tiger Reserves, bird sanctuaries, folk dances Charkula/Kajri/Rasiya/Nautanki, gharanas, fairs)",
    ],
    "UP Current Affairs": [
        "UP Budget 2025-26 & 2026-27 key allocations, fiscal deficit targets, infrastructure & social sector schemes",
        "UP Flagship Schemes (CM Yuva Udyami Vikas Abhiyan, Kanya Sumangala, Vishwakarma Shram Samman, Abhyudaya, Zero Poverty)",
        "UP Mega Infrastructure (Ganga Expressway, Bundelkhand/Purvanchal Expressways, Noida International Airport Jewar, Defence Industrial Corridor)",
        "UP Recent Policies (Solar Energy, EV Manufacturing, Semiconductor, Data Centre, Tourism & Green Hydrogen policies)",
        "UP Recent GI Tags, Awards, Appointments, Sports achievements & Summits (UP Global Investors Summit, Mahakumbh initiatives)",
        "UP National Rankings & Reports (NITI Aayog, Swachh Survekshan, Ease of Doing Business, Export Preparedness, PM-Awas/Jal Jeevan)",
    ],
    "General Studies": [
        "Indian Polity (Key Constitutional Amendments 42/44/73/74/86/101/106, Fundamental Rights vs DPSP, Writs, Schedules, Emergency)",
        "Modern Indian History (Regulating/Charter/GOI Acts, Governor-Generals/Viceroys, INC sessions, Revolutionary & Gandhian movements)",
        "Indian Geography (Himalayan passes, Peninsular vs Himalayan rivers, Monsoon/El-Nino, Soil types, Biosphere reserves & minerals)",
        "Indian Economy (RBI Repo/Reverse Repo/CRR/SLR/OMOs, Inflation CPI/WPI, GST Council, Finance Commission, NITI Aayog, Fiscal policy)",
        "General Science — Physics & Chemistry (Optics/lenses/MIR, Electricity/Ohm/Kirchhoff, Alloys/Ores, Acids/Bases/pH, Polymers/Isotopes)",
        "General Science — Biology & Environment (Vitamins/deficiencies, Human endocrine hormones, Blood groups/diseases, Ecology/COP/Ramsar)",
    ],
}

# Explicit ban on overused beginner clichés so the engine generates genuinely tricky, exam-grade questions
OVERUSED_CLICHES = (
    "initial setting time of OPC (30 min), final setting time of OPC (10 hr), modular ratio for M20 (13.33), "
    "Vicat apparatus for consistency, full form of CPU/RAM/ROM/HTML/HTTP/URL, capital of Uttar Pradesh, "
    "number of districts in UP (75), unit of force (Newton), boiling point of water, basic definitions."
)

BAD_PLACEHOLDERS = {
    "n/a",
    "none",
    "null",
    "tbd",
    "unknown",
    "option a",
    "option b",
    "option c",
    "option d",
}

_STOPWORDS = {
    "the", "is", "are", "was", "were", "be", "been", "being", "a", "an", "of", "in", "on", "at",
    "to", "for", "from", "by", "with", "as", "of", "which", "what", "when", "where", "who",
    "following", "statement", "statements", "correct", "incorrect", "true", "false", "not",
    "according", "value", "called", "known", "used", "about", "among", "given", "below",
    "between", "into", "that", "this", "these", "those", "does", "do", "can", "will", "should",
    "must", "have", "has", "had", "its", "their", "or", "and", "if", "then", "than", "also",
}


class MCQOptions(BaseModel):
    A: str
    B: str
    C: str
    D: str


class GeneratedMCQ(BaseModel):
    question_en: str
    question_hi: str
    options_en: MCQOptions
    options_hi: MCQOptions
    correct_answer: str
    explanation_en: str
    explanation_hi: str
    difficulty: str = "Hard"
    topic: str = ""
    source_page: Optional[int] = None
    question_type: str = "Tricky"


class QuestionBatchPayload(BaseModel):
    questions: List[GeneratedMCQ] = Field(default_factory=list)


class ReviewVerdict(BaseModel):
    index: int
    approved: bool
    recalculated_correct_answer: Optional[str] = None


class ReviewBatchPayload(BaseModel):
    reviews: List[ReviewVerdict] = Field(default_factory=list)


def _get_client() -> Optional[genai.Client]:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        logger.error("GEMINI_API_KEY missing in environment variables.")
        return None
    return genai.Client(api_key=api_key)


async def _call_with_retry(func, *args, max_retries: int = 3, base_delay: float = 2.0, **kwargs):
    last_err = None
    for attempt in range(1, max_retries + 1):
        try:
            return await asyncio.to_thread(func, *args, **kwargs)
        except Exception as e:
            last_err = e
            err_str = str(e).lower()
            retryable = any(
                k in err_str
                for k in (
                    "429",
                    "resource_exhausted",
                    "rate",
                    "503",
                    "500",
                    "deadline",
                    "timeout",
                    "unavailable",
                    "connection",
                )
            )
            logger.warning(f"Provider call attempt {attempt}/{max_retries} failed: {e}")
            if not retryable or attempt == max_retries:
                break
            await asyncio.sleep(base_delay * (2 ** (attempt - 1)))
    raise RuntimeError(f"Provider failed: {last_err}")


def _clean_text(text: str) -> str:
    return " ".join(str(text or "").strip().split())


def _clean_option(text: str) -> str:
    val = _clean_text(text)
    for prefix in ("A)", "B)", "C)", "D)", "a)", "b)", "c)", "d)", "A.", "B.", "C.", "D."):
        if val.startswith(prefix):
            val = val[len(prefix):].strip()
    return val[:95]


def extract_concept_tokens(text: str) -> Set[str]:
    """Extracts normalized meaningful keywords & numbers for near-duplicate detection."""
    cleaned = re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()
    tokens = {tok for tok in cleaned.split() if len(tok) >= 2 and tok not in _STOPWORDS}
    return tokens


def is_near_duplicate(candidate_text: str, existing_token_sets: List[Set[str]]) -> bool:
    """
    Catches reworded duplicates of the same question using Jaccard + overlap similarity.
    Example: 'Modular ratio for M20 concrete as per IS 456' vs 'As per IS 456, modular ratio m for M20'.
    """
    cand_tokens = extract_concept_tokens(candidate_text)
    if len(cand_tokens) < 3:
        return False
    for ref in existing_token_sets:
        if len(ref) < 3:
            continue
        inter = len(cand_tokens & ref)
        if inter < 3:
            continue
        union = len(cand_tokens | ref)
        jaccard = inter / union if union else 0.0
        overlap = inter / min(len(cand_tokens), len(ref))
        if jaccard >= 0.56 or (overlap >= 0.72 and min(len(cand_tokens), len(ref)) >= 4):
            return True
    return False


def _sanitize_raw_items(
    items: List[GeneratedMCQ],
    existing_sigs: Set[str],
    existing_token_sets: Optional[List[Set[str]]] = None,
) -> List[GeneratedMCQ]:
    valid_items: List[GeneratedMCQ] = []
    batch_sigs: Set[str] = set()
    token_sets: List[Set[str]] = list(existing_token_sets or [])

    for q in items:
        q_en = _clean_text(q.question_en)
        q_hi = _clean_text(q.question_hi)
        exp_en = _clean_text(q.explanation_en)
        exp_hi = _clean_text(q.explanation_hi)
        ans = _clean_text(q.correct_answer).upper()[:1]

        opts_en = [
            _clean_option(q.options_en.A),
            _clean_option(q.options_en.B),
            _clean_option(q.options_en.C),
            _clean_option(q.options_en.D),
        ]
        opts_hi = [
            _clean_option(q.options_hi.A),
            _clean_option(q.options_hi.B),
            _clean_option(q.options_hi.C),
            _clean_option(q.options_hi.D),
        ]

        if len(q_en) < 10 or q_en.lower() in BAD_PLACEHOLDERS:
            continue
        if len(q_hi) < 6 or q_hi.lower() in BAD_PLACEHOLDERS:
            q_hi = q_en
        if ans not in {"A", "B", "C", "D"}:
            continue
        if any(not o or o.lower() in BAD_PLACEHOLDERS for o in opts_en):
            continue
        if len(set(o.lower() for o in opts_en)) < 4:
            continue

        opts_hi = [
            oh if (oh and oh.lower() not in BAD_PLACEHOLDERS) else oe
            for oe, oh in zip(opts_en, opts_hi)
        ]

        if len(exp_en) < 4 or exp_en.lower() in BAD_PLACEHOLDERS:
            exp_en = exp_hi if len(exp_hi) >= 4 else "Verified exam standard concept."
        if len(exp_hi) < 4 or exp_hi.lower() in BAD_PLACEHOLDERS:
            exp_hi = exp_en

        sig = q_en.lower()[:140]
        if sig in existing_sigs or sig in batch_sigs:
            continue
        if is_near_duplicate(q_en, token_sets):
            continue

        batch_sigs.add(sig)
        token_sets.append(extract_concept_tokens(q_en))

        valid_items.append(
            GeneratedMCQ(
                question_en=q_en[:240],
                question_hi=q_hi[:240],
                options_en=MCQOptions(A=opts_en[0], B=opts_en[1], C=opts_en[2], D=opts_en[3]),
                options_hi=MCQOptions(A=opts_hi[0], B=opts_hi[1], C=opts_hi[2], D=opts_hi[3]),
                correct_answer=ans,
                explanation_en=exp_en[:185],
                explanation_hi=exp_hi[:185],
                difficulty=_clean_text(q.difficulty) or "Hard",
                topic=_clean_text(q.topic)[:80],
                source_page=q.source_page if (q.source_page and q.source_page > 0) else None,
                question_type=_clean_text(q.question_type)[:60] or "Tricky",
            )
        )

    return valid_items


def _finalize_reviewed(
    raw_items: List[GeneratedMCQ],
    verdict_map: Dict[int, ReviewVerdict],
    category: str,
    subject: str,
    existing_sigs: Set[str],
) -> List[Dict[str, Any]]:
    letter_to_idx = {"A": 0, "B": 1, "C": 2, "D": 3}
    accepted: List[Dict[str, Any]] = []

    for idx, q in enumerate(raw_items):
        verdict = verdict_map.get(idx)
        if not verdict or not verdict.approved:
            continue

        recalc = _clean_text(verdict.recalculated_correct_answer or "").upper()[:1]
        ans_letter = recalc if recalc in letter_to_idx else q.correct_answer
        if ans_letter not in letter_to_idx:
            continue

        sig = q.question_en.strip().lower()[:140]
        if sig in existing_sigs:
            continue

        opts_en = [q.options_en.A, q.options_en.B, q.options_en.C, q.options_en.D]
        opts_hi = [q.options_hi.A, q.options_hi.B, q.options_hi.C, q.options_hi.D]

        accepted.append(
            {
                "category": category,
                "subject": subject,
                "question": q.question_en,
                "question_en": q.question_en,
                "question_hi": q.question_hi,
                "options": opts_en,
                "options_en": opts_en,
                "options_hi": opts_hi,
                "correct_id": letter_to_idx[ans_letter],
                "explanation": q.explanation_hi or q.explanation_en,
                "explanation_en": q.explanation_en,
                "explanation_hi": q.explanation_hi,
                "difficulty": q.difficulty,
                "topic": q.topic or subject,
                "question_type": q.question_type,
            }
        )
        existing_sigs.add(sig)

    return accepted


def format_poll_content(q: Dict[str, Any], lang: str = "bi", prefix: str = "") -> Tuple[str, List[str], str]:
    """
    Formats a question record for Telegram Quiz Polls safely within strict Telegram limits:
      - question <= 298 chars
      - each option <= 98 chars
      - explanation <= 198 chars
    lang: 'bi' (English + Hindi), 'hi' (Hindi), 'en' (English)
    """
    q_en = _clean_text(q.get("question_en") or q.get("question", ""))
    q_hi = _clean_text(q.get("question_hi") or q_en)
    opts_en = [_clean_text(o) for o in (q.get("options_en") or q.get("options") or [])[:4]]
    opts_hi = [_clean_text(o) for o in (q.get("options_hi") or opts_en)[:4]]
    exp_en = _clean_text(q.get("explanation_en") or q.get("explanation", ""))
    exp_hi = _clean_text(q.get("explanation_hi") or exp_en)

    if lang == "hi":
        q_text = f"{prefix}{q_hi}"[:298]
        options = [o[:98] for o in opts_hi]
        explanation = exp_hi[:198]
    elif lang == "en":
        q_text = f"{prefix}{q_en}"[:298]
        options = [o[:98] for o in opts_en]
        explanation = exp_en[:198]
    else:
        if q_en.lower() == q_hi.lower():
            q_text = f"{prefix}{q_en}"[:298]
        else:
            combined_q = f"{prefix}{q_en}\n{q_hi}"
            if len(combined_q) <= 298:
                q_text = combined_q
            elif len(f"{q_en}\n{q_hi}") <= 298:
                q_text = f"{q_en}\n{q_hi}"
            else:
                avail_each = max(80, (295 - len(prefix)) // 2)
                q_text = f"{prefix}{q_en[:avail_each]}\n{q_hi[:avail_each]}"[:298]

        options = []
        for oe, oh in zip(opts_en, opts_hi):
            if not oh or oe.lower() == oh.lower():
                options.append(oe[:98])
            else:
                combo = f"{oe} / {oh}"
                if len(combo) <= 98:
                    options.append(combo)
                else:
                    options.append(f"{oe[:46]} / {oh[:46]}"[:98])

        if exp_en.lower() == exp_hi.lower():
            explanation = exp_hi[:198]
        else:
            combo_exp = f"{exp_hi} | {exp_en}"
            explanation = combo_exp if len(combo_exp) <= 198 else exp_hi[:198]

    return q_text, options, explanation


async def fetch_verified_subject_batch(
    category: str,
    subject: str,
    count: int = DEFAULT_BATCH_SIZE,
    existing_questions: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Silently builds & audits a fresh, HARD/TRICKY bilingual batch of UPSSSC JE / AE-grade questions."""
    client = _get_client()
    if client is None:
        return []

    n = max(1, min(int(count), MAX_BATCH_SIZE))
    existing_list = existing_questions or []
    existing_sigs = {
        str(x.get("question_en") or x.get("question", "")).strip().lower()[:140]
        for x in existing_list
        if (x.get("question_en") or x.get("question"))
    }
    subject_token_sets = [
        extract_concept_tokens(str(x.get("question_en") or x.get("question", "")))
        for x in existing_list
        if (x.get("subject") == subject or not x.get("subject"))
        and (x.get("question_en") or x.get("question"))
    ]

    # Rotate deep sub-topics so every refill explores fresh syllabus areas
    all_subtopics = SUBJECT_SUBTOPICS.get(subject, [])
    if all_subtopics:
        pick_k = min(4, len(all_subtopics))
        chosen_subtopics = random.sample(all_subtopics, k=pick_k)
        subtopic_block = (
            "MANDATORY FOCUS SUB-TOPICS FOR THIS BATCH (distribute questions across these specific areas):\n- "
            + "\n- ".join(chosen_subtopics)
        )
    else:
        subtopic_block = f"Cover diverse, advanced, non-obvious sub-topics inside {subject}."

    # Pass up to 40 existing questions from this subject to block concept repetition
    recent_samples = [
        str(x.get("question_en") or x.get("question", ""))[:95]
        for x in existing_list
        if x.get("subject") == subject and (x.get("question_en") or x.get("question"))
    ][-40:]
    avoid_block = (
        "DO NOT repeat or rephrase ANY concept from these already existing questions:\n- "
        + "\n- ".join(recent_samples)
        if recent_samples
        else ""
    )

    gen_prompt = f"""
You are a senior UPSSSC JE / SSC JE Mains / UPPSC AE exam paper setter ({category}) famous for crafting TOUGH, CONCEPTUAL, and TRICKY ("फंसने वाले") questions that differentiate top rankers from average students.
Subject: {subject}

Create {n} completely original, high-difficulty, BILINGUAL (English + Hindi) MCQs.

DIFFICULTY & TRAP DESIGN (STRICTLY ENFORCE):
- 65% HARD / TRICKY ("Exam-Trap") questions + 35% HIGH-MODERATE analytical/numerical questions. ZERO trivial/basic 1-liner definitions!
- Include a strong mix of:
  1. **Tricky Numericals:** multi-step formulas, unit-conversion traps (mm vs m, MPa vs kN/m², radius vs diameter, factor-of-2 or safety-factor traps) where wrong options match common student calculation mistakes.
  2. **Negative / Exception Traps:** "Which of the following is NOT true / INCORRECT / EXCEPTION?" ("निम्नलिखित में से कौन-सा असत्य/गलत है?").
  3. **Close-Concept Confusion & IS/IRC Code Clauses:** subtle distinctions (e.g., WSM vs LSM, Kennedy vs Lacey, Bowditch vs Transit, 2NF vs 3NF, TCP vs UDP, specific IS 456/800/10262/1200/10500/IRC clauses).
  4. **Statement / Assertion Traps:** short crisp two-condition checks or "if X doubles, Y becomes..." proportional traps.
- STRICTLY FORBIDDEN OVERUSED CLICHÉS: Do NOT ask {OVERUSED_CLICHES}
- Set `difficulty` to "Hard" for tough/trap questions and "Moderate" for analytical ones.

{subtopic_block}

STRICT BILINGUAL & TELEGRAM POLL LENGTH RULES:
1. Provide BOTH `question_en` (crisp English, max 122 characters) AND `question_hi` (accurate natural technical Hindi, max 126 characters).
2. Provide 4 distinct, realistic, closely competing options in `options_en` (max 42 chars each) AND matching Hindi in `options_hi` (max 44 chars each). For purely numeric/unit/code values (like "13.33", "IS 456", "0.42 d"), keep the identical value in both `options_en` and `options_hi`.
3. Do NOT include A)/B)/C)/D) prefixes or exam names/years inside questions or options.
4. `correct_answer` must be a single letter: "A", "B", "C", or "D". Balance correct answers across A, B, C, D.
5. Provide crisp `explanation_en` (max 92 chars) and `explanation_hi` (max 96 chars) explaining the exact formula/clause/trap. Never mention AI or models.
6. Double-check every calculation, sign convention, unit, and IS-code value before outputting.
7. Set `source_page` to null.
{avoid_block}
"""

    try:
        gen_resp = await _call_with_retry(
            client.models.generate_content,
            model=GENERATOR_MODEL,
            contents=gen_prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=QuestionBatchPayload,
                temperature=0.65,
            ),
        )
        raw_text = (getattr(gen_resp, "text", None) or "").strip()
        if not raw_text:
            return []

        batch = QuestionBatchPayload.model_validate_json(raw_text)
        raw_items = _sanitize_raw_items(batch.questions, existing_sigs, subject_token_sets)
        if not raw_items:
            return []

        await asyncio.sleep(RATE_LIMIT_DELAY_SEC)

        audit_payload = [
            {
                "index": i,
                "question_en": q.question_en,
                "question_hi": q.question_hi,
                "options_en": q.options_en.model_dump(),
                "options_hi": q.options_hi.model_dump(),
                "correct_answer": q.correct_answer,
                "explanation_en": q.explanation_en,
            }
            for i, q in enumerate(raw_items)
        ]

        review_prompt = f"""
You are a strict independent UPSSSC JE / GATE engineering exam auditor.
Carefully verify each hard/tricky bilingual MCQ below:
1. Independent recalculation of all numericals, formulas, units, and IS/IRC code clauses (reject any wrong math or outdated standard).
2. Confirm there is ONLY ONE unambiguously correct option and no flawed "NOT/INCORRECT" logic errors.
3. Verify Hindi translation accurately preserves technical terms, negations ("नहीं/असत्य"), and exact option order (A, B, C, D).
Reject (`approved: false`) any ambiguous, factually wrong, or mistranslated item.
If the marked answer key is wrong but one of the 4 options is mathematically exact, set `recalculated_correct_answer` ("A", "B", "C", or "D").

Items:
{json.dumps(audit_payload, ensure_ascii=False)}
"""
        rev_resp = await _call_with_retry(
            client.models.generate_content,
            model=REVIEWER_MODEL,
            contents=review_prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=ReviewBatchPayload,
                temperature=0.1,
            ),
        )
        rev_text = (getattr(rev_resp, "text", None) or "").strip()
        if not rev_text:
            return []

        rev_obj = ReviewBatchPayload.model_validate_json(rev_text)
        verdict_map = {v.index: v for v in rev_obj.reviews}
        return _finalize_reviewed(raw_items, verdict_map, category, subject, existing_sigs)

    except Exception as exc:
        logger.exception(f"Subject batch generation error ({subject}): {exc}")
        return []


async def fetch_verified_pdf_batch(
    pdf_path: str,
    count: int = 15,
    subject_hint: str = "Civil Engineering",
    category: str = "Civil",
    existing_questions: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List[Dict[str, Any]], str]:
    """Admin-only direct native PDF to verified hard/tricky bilingual MCQ pipeline."""
    if not os.path.exists(pdf_path) or os.path.getsize(pdf_path) == 0:
        return [], "PDF फ़ाइल खाली या अमान्य है।"
    if os.path.getsize(pdf_path) > MAX_PDF_BYTES:
        return [], "PDF का आकार अधिकतम सीमा से अधिक है।"
    with open(pdf_path, "rb") as f:
        if f.read(5) != b"%PDF-":
            return [], "वैध PDF हेडर नहीं मिला।"

    client = _get_client()
    if client is None:
        return [], "API Key सेट नहीं है।"

    n = max(1, min(int(count), MAX_BATCH_SIZE))
    existing_list = existing_questions or []
    existing_sigs = {
        str(x.get("question_en") or x.get("question", "")).strip().lower()[:140]
        for x in existing_list
        if (x.get("question_en") or x.get("question"))
    }
    subject_token_sets = [
        extract_concept_tokens(str(x.get("question_en") or x.get("question", "")))
        for x in existing_list
        if (x.get("question_en") or x.get("question"))
    ]

    uploaded_file = None
    try:
        uploaded_file = await _call_with_retry(
            client.files.upload,
            file=pdf_path,
            config={"mime_type": "application/pdf"},
        )
        for _ in range(10):
            if getattr(getattr(uploaded_file, "state", None), "name", "ACTIVE") == "ACTIVE":
                break
            await asyncio.sleep(1.5)
            uploaded_file = await asyncio.to_thread(client.files.get, name=uploaded_file.name)

        gen_prompt = f"""
Analyze the attached PDF deeply (formulas, tables, exceptions, numericals, IS clauses, tricky notes).
Create {n} challenging, tricky, exam-grade BILINGUAL (English + Hindi) MCQs for UPSSSC JE ({subject_hint}).
Rules:
1. Prioritize conceptual traps, numericals, exception/NOT-true questions, and close distractors directly grounded in the PDF.
2. Provide BOTH `question_en` (max 122 chars) and `question_hi` (max 126 chars).
3. Provide 4 complete distinct options in `options_en` (max 42 chars each) and matching `options_hi` (max 44 chars each), with no A)/B) prefixes or exam/year tags.
4. `correct_answer` must be a single letter: "A", "B", "C", or "D".
5. Provide crisp `explanation_en` (max 92 chars) and `explanation_hi` (max 96 chars). Verify all math and units.
6. Never invent facts not supported by the PDF.
"""
        gen_resp = await _call_with_retry(
            client.models.generate_content,
            model=GENERATOR_MODEL,
            contents=[uploaded_file, gen_prompt],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=QuestionBatchPayload,
                temperature=0.4,
            ),
        )
        raw_text = (getattr(gen_resp, "text", None) or "").strip()
        if not raw_text:
            return [], "कोई सवाल प्राप्त नहीं हुआ।"

        batch = QuestionBatchPayload.model_validate_json(raw_text)
        raw_items = _sanitize_raw_items(batch.questions, existing_sigs, subject_token_sets)
        if not raw_items:
            return [], "सभी सवाल पहले से मौजूद या अमान्य हैं।"

        await asyncio.sleep(RATE_LIMIT_DELAY_SEC)

        audit_payload = [
            {
                "index": i,
                "question_en": q.question_en,
                "question_hi": q.question_hi,
                "options_en": q.options_en.model_dump(),
                "options_hi": q.options_hi.model_dump(),
                "correct_answer": q.correct_answer,
                "explanation_en": q.explanation_en,
            }
            for i, q in enumerate(raw_items)
        ]
        review_prompt = f"""
Audit every bilingual MCQ below strictly against the attached PDF.
Check completeness, 4 distinct options, accurate Hindi translation, exact answer key, recalculated math/units, and source consistency.
Reject any flawed or unsupported item.

Items:
{json.dumps(audit_payload, ensure_ascii=False)}
"""
        rev_resp = await _call_with_retry(
            client.models.generate_content,
            model=REVIEWER_MODEL,
            contents=[uploaded_file, review_prompt],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=ReviewBatchPayload,
                temperature=0.1,
            ),
        )
        rev_text = (getattr(rev_resp, "text", None) or "").strip()
        if not rev_text:
            return [], "ऑडिट प्रक्रिया पूरी नहीं हुई।"

        rev_obj = ReviewBatchPayload.model_validate_json(rev_text)
        verdict_map = {v.index: v for v in rev_obj.reviews}
        accepted = _finalize_reviewed(raw_items, verdict_map, category, subject_hint, existing_sigs)
        return accepted, "OK"

    except Exception as exc:
        logger.exception("PDF processing error")
        return [], str(exc)

    finally:
        if uploaded_file is not None and getattr(uploaded_file, "name", None):
            try:
                await asyncio.to_thread(client.files.delete, name=uploaded_file.name)
            except Exception:
                pass


def save_bank(
    questions: List[Dict[str, Any]],
    json_path: str = "questions.json",
    overwrite: bool = False,
) -> int:
    existing: List[Dict[str, Any]] = []
    if not overwrite and os.path.exists(json_path):
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, list):
                    existing = loaded
        except Exception:
            existing = []

    seen = {
        str(x.get("question_en") or x.get("question", "")).strip().lower()[:140]
        for x in existing
    }
    token_sets_by_sub: Dict[str, List[Set[str]]] = {}
    for x in existing:
        sub = str(x.get("subject", ""))
        txt = str(x.get("question_en") or x.get("question", ""))
        if txt:
            token_sets_by_sub.setdefault(sub, []).append(extract_concept_tokens(txt))

    added = 0
    for q in questions:
        txt = str(q.get("question_en") or q.get("question", "")).strip()
        sig = txt.lower()[:140]
        sub = str(q.get("subject", ""))
        sub_tokens = token_sets_by_sub.setdefault(sub, [])
        if sig and sig not in seen and not is_near_duplicate(txt, sub_tokens):
            existing.append(q)
            seen.add(sig)
            sub_tokens.append(extract_concept_tokens(txt))
            added += 1

    if overwrite or added > 0:
        tmp = f"{json_path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(existing, f, ensure_ascii=False, indent=2)
        os.replace(tmp, json_path)

    return added
