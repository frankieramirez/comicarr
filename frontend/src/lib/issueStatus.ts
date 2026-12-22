import {
  IN_FLIGHT_FULFILLMENT_STATE_VALUES,
  OWNED_FULFILLMENT_STATE_VALUES,
  SEARCHABLE_ISSUE_STATE_VALUES,
  WANTABLE_ISSUE_STATE_VALUES,
} from "@/types/states.generated";

const OWNED = new Set<string>(OWNED_FULFILLMENT_STATE_VALUES);
const IN_FLIGHT = new Set<string>(IN_FLIGHT_FULFILLMENT_STATE_VALUES);
const SEARCHABLE = new Set<string>(SEARCHABLE_ISSUE_STATE_VALUES);
const WANTABLE = new Set<string>(WANTABLE_ISSUE_STATE_VALUES);

/** A file is in the library. Takes a stored or a display status, any case. */
export function isOwnedStatus(status: string | null | undefined): boolean {
  return OWNED.has((status ?? "").toLowerCase());
}

/** A grab is under way. Takes a stored or a display status, any case. */
export function isInFlightStatus(status: string | null | undefined): boolean {
  return IN_FLIGHT.has((status ?? "").toLowerCase());
}

/** Nothing is on disk, and a search can still fix that. */
export function isSearchableStatus(status: string): boolean {
  return SEARCHABLE.has(status);
}

/** The user probably wants to want it when they open the issue. */
export function isWantableStatus(status: string): boolean {
  return WANTABLE.has(status);
}
