import type {
  InvalidateQueryFilters,
  Query,
  QueryClient,
} from "@tanstack/react-query";

/**
 * Refetches what a change made out of date. TanStack Query starts a running
 * refetch over, but not a first load, nor one for a page that was left. Such an
 * answer may have been read before the change and would then count as fresh, so
 * it is asked for once more when it has arrived, however many changes overtook
 * it.
 */
export function createRefetchChanged(queryClient: QueryClient) {
  const overtaken = new Set<Query>();

  return (filters: InvalidateQueryFilters): Promise<void> => {
    for (const query of queryClient
      .getQueryCache()
      .findAll({ ...filters, fetchStatus: "fetching" })) {
      if (query.state.data !== undefined && query.isActive()) continue;
      if (overtaken.has(query)) continue;
      overtaken.add(query);
      const forget = () => overtaken.delete(query);
      void Promise.resolve(query.promise).then(() => {
        forget();
        return queryClient.invalidateQueries({
          predicate: (other) => other === query,
        });
      }, forget);
    }
    return queryClient.invalidateQueries(filters);
  };
}
