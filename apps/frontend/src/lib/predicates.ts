// Human labels for the claim predicates the pipeline is known to emit
// (packages/composer-scrapers/.../wikidata/parse.py and friends). Unknown
// predicates fall back to a readable transform; only HIDDEN_PREDICATES are left out.

const PREDICATE_LABELS: Record<string, string> = {
  has_profession: "Profession",
  born_on: "Born",
  died_on: "Died",
  born_in: "Place of birth",
  died_in: "Place of death",
  citizen_of: "Citizenship",
  has_genre: "Genre",
  in_movement: "Movement",
  studied_at: "Studied at",
  taught_at: "Taught at",
  performs_as: "Performs as",
  also_known_as: "Also known as",
  // Works: what a piece is, when it was written, and how it was first heard.
  composed: "Composed",
  composed_in: "Year composed",
  duration_minutes: "Duration (minutes)",
  orchestration: "Instrumentation",
  written_for: "Scored for",
  includes_instrument: "Instruments used",
  in_key: "Key",
  catalogue_number: "Catalogue number",
  arrangement_of: "Arrangement of",
  part_of: "Part of",
  first_performed_on: "Premiered",
  premiered_at: "Premiere venue",
  dedicated_to: "Dedicated to",
  program_note_by: "Programme note by",
  // Editions: what a publisher's catalogue states about a printed score.
  published_by: "Publisher",
  published_in: "Published",
  edited_by: "Editor",
  fingering_by: "Fingering",
  arranged_by: "Arranger",
  text_by: "Text by",
  edition_type: "Edition",
  difficulty_level: "Difficulty",
  page_count: "Pages",
  ismn: "ISMN",
  isbn: "ISBN",
  // Ensembles, institutions, teaching lineages.
  member_of: "Member of",
  founded_in: "Founded",
  based_in: "Based in",
  student_of: "Studied with",
  teacher_of: "Taught",
  influenced_by: "Influenced by",
  // Family, labelled by what the object is to the subject: child_of names a parent.
  child_of: "Parent",
  parent_of: "Child",
  spouse_of: "Spouse",
  sibling_of: "Sibling",
  recorded_on: "Recorded",
  recorded_at: "Recording venue",
  sitelink_count: "Wikipedia sitelinks",
  statement_count: "Wikidata statements",
  identifier_count: "External identifiers",
  work_count: "Catalogued works",
};

// Popularity/bookkeeping counters, shown apart from the biographical facts.
export const METRIC_PREDICATES = new Set([
  "sitelink_count",
  "statement_count",
  "identifier_count",
  "work_count",
]);

// One source's own bookkeeping (the NY Phil archive's appearance summary), not
// facts about the person; left out of the page entirely.
export const HIDDEN_PREDICATES = new Set(["program_count", "first_season", "last_season"]);

export function predicateLabel(predicate: string): string {
  const known = PREDICATE_LABELS[predicate];
  if (known) return known;
  const words = predicate.replaceAll("_", " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}
