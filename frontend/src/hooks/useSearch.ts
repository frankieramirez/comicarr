import {
  useQuery,
  useMutation,
  useQueryClient,
  type UseQueryResult,
  type UseMutationResult,
  type UseQueryOptions,
} from "@tanstack/react-query";
import { apiRequest } from "@/lib/api";
import type { SearchResult, PaginationMeta } from "@/types";

/**
 * Present while the server has not read every result yet: the rows are the
 * best of the `read` results it has, not of all `total`.
 */
interface SortingProgress {
  read: number;
  total: number;
  /** Why reading stopped. */
  error?: string;
}

/** What was searched for when no series is called what was typed. */
interface LoosenedSearch {
  name: string;
  year: string | null;
}

type SearchProvider = "comicvine" | "metron" | "mangadex" | "myanimelist";

interface SearchResponse {
  results: SearchResult[];
  /** The provider the server asked. */
  searched?: SearchProvider;
  pagination: PaginationMeta;
  sorting?: SortingProgress;
  loosened?: LoosenedSearch;
}

interface RawSearchResult {
  comicimage?: string | null;
  comicthumb?: string | null;
  [key: string]: unknown;
}

type RawSearchResponse =
  | RawSearchResult[]
  | {
      results?: RawSearchResult[];
      searched?: SearchProvider;
      pagination?: PaginationMeta;
      sorting?: SortingProgress;
      loosened?: LoosenedSearch;
    };

function isReading(data: RawSearchResponse | undefined): boolean {
  return (
    !!data && !Array.isArray(data) && !!data.sorting && !data.sorting.error
  );
}

/** Page sizes the Search page offers. The server caps a page at 100. */
export const SEARCH_PAGE_SIZES = [20, 50, 100] as const;
export const DEFAULT_SEARCH_PAGE_SIZE = 20;

/**
 * Search for comics with server-side pagination
 */
export function useSearchComics(
  query: string,
  page = 1,
  sortBy: string | null = null,
  limit: number = DEFAULT_SEARCH_PAGE_SIZE,
  options: Partial<
    UseQueryOptions<RawSearchResponse, Error, SearchResponse>
  > = {},
): UseQueryResult<SearchResponse> {
  const offset = (page - 1) * limit;

  return useQuery({
    queryKey: ["search", query, page, sortBy, limit],
    queryFn: ({ signal }) =>
      apiRequest<RawSearchResponse>(
        "POST",
        "/api/search/comics",
        {
          name: query,
          limit,
          offset,
          ...(sortBy ? { sort: sortBy } : {}),
        },
        signal,
      ),
    select: (data: RawSearchResponse): SearchResponse => {
      if (Array.isArray(data)) {
        return {
          results: data.map((comic) => ({
            ...comic,
            image: comic.comicimage || comic.comicthumb || null,
          })) as SearchResult[],
          pagination: {
            total: data.length,
            limit,
            offset,
            returned: data.length,
          },
        };
      }
      return {
        results: (data.results || []).map((comic) => ({
          ...comic,
          image: comic.comicimage || comic.comicthumb || null,
        })) as SearchResult[],
        pagination: data.pagination || { total: 0, limit, offset, returned: 0 },
        searched: data.searched,
        sorting: data.sorting,
        loosened: data.loosened,
      };
    },
    enabled: !!query && query.length > 2,
    // Each request reads 100 more results: ask until the list is whole.
    refetchInterval: ({ state }) =>
      state.status !== "error" && isReading(state.data) ? 100 : false,
    refetchIntervalInBackground: true,
    staleTime: 10 * 60 * 1000,
    ...options,
  });
}

/**
 * Search for manga using MangaDex
 */
export function useSearchManga(
  query: string,
  page = 1,
  sortBy = "relevance",
  limit: number = DEFAULT_SEARCH_PAGE_SIZE,
  options: Partial<
    UseQueryOptions<RawSearchResponse, Error, SearchResponse>
  > = {},
): UseQueryResult<SearchResponse> {
  const offset = (page - 1) * limit;

  return useQuery({
    queryKey: ["search", "manga", query, page, sortBy, limit],
    queryFn: ({ signal }) =>
      apiRequest<RawSearchResponse>(
        "POST",
        "/api/search/manga",
        {
          name: query,
          limit,
          offset,
          sort: sortBy,
        },
        signal,
      ),
    select: (data: RawSearchResponse): SearchResponse => {
      if (Array.isArray(data)) {
        return {
          results: data.map((manga) => ({
            ...manga,
            image: manga.comicimage || manga.comicthumb || null,
          })) as SearchResult[],
          pagination: {
            total: data.length,
            limit,
            offset,
            returned: data.length,
          },
        };
      }
      return {
        results: (data.results || []).map((manga) => ({
          ...manga,
          image: manga.comicimage || manga.comicthumb || null,
        })) as SearchResult[],
        pagination: data.pagination || { total: 0, limit, offset, returned: 0 },
        searched: data.searched,
      };
    },
    enabled: !!query && query.length > 2,
    staleTime: 10 * 60 * 1000,
    ...options,
  });
}

export type AddSeriesInput = string | { id: string; folder?: string };

function addSeriesBody(input: AddSeriesInput) {
  return typeof input === "string" ? { id: input } : input;
}

/**
 * Add a comic to the library
 */
export function useAddComic(): UseMutationResult<
  unknown,
  Error,
  AddSeriesInput
> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (input: AddSeriesInput) =>
      apiRequest("POST", "/api/search/add", addSeriesBody(input)),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["series"] });
    },
  });
}

/**
 * Add a manga to the library
 */
export function useAddManga(): UseMutationResult<
  unknown,
  Error,
  AddSeriesInput
> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (input: AddSeriesInput) =>
      apiRequest("POST", "/api/search/add-manga", addSeriesBody(input)),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["series"] });
    },
  });
}
