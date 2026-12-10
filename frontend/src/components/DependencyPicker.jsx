import { useState, useRef, useEffect } from "react";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { searchJobs } from "../api/jobs";
import { useDebouncedValue } from "../hooks/useDebouncedValue";

const MAX_DEPS = 3;
const SEARCH_LIMIT = 20;
const SEARCH_DEBOUNCE_MS = 300;

/**
 * Pick up to 3 parent jobs.
 *
 * Options come from a server-side name search (active jobs only, top 20),
 * so the picker works no matter how many jobs the user has. Names of
 * selected jobs are remembered locally so their chips keep showing a name
 * even when they are not in the current search results.
 */
export default function DependencyPicker({ selectedIds = [], onChange }) {
  const [searchTerm, setSearchTerm] = useState("");
  const [isOpen, setIsOpen] = useState(false);
  const [knownJobs, setKnownJobs] = useState({}); // id -> job, for chip labels
  const containerRef = useRef(null);

  const debouncedTerm = useDebouncedValue(searchTerm.trim(), SEARCH_DEBOUNCE_MS);
  const { data, isFetching, isError } = useQuery({
    queryKey: ["job-search", debouncedTerm],
    queryFn: ({ signal }) => searchJobs(debouncedTerm, SEARCH_LIMIT, signal),
    enabled: isOpen,
    staleTime: 30_000,
    // Keep showing the previous results while a new search loads, so the
    // list doesn't flash empty on every keystroke pause.
    placeholderData: keepPreviousData,
  });

  // Close dropdown on outside click
  useEffect(() => {
    const handleClick = (e) => {
      if (containerRef.current && !containerRef.current.contains(e.target)) {
        setIsOpen(false);
      }
    };
    document.addEventListener("mousedown", handleClick);
    return () => document.removeEventListener("mousedown", handleClick);
  }, []);

  const results = data?.items || [];
  const availableJobs = results.filter((j) => j.is_active && !selectedIds.includes(j.id));

  const addDep = (job) => {
    if (selectedIds.length < MAX_DEPS) {
      setKnownJobs((prev) => ({ ...prev, [job.id]: job }));
      onChange([...selectedIds, job.id]);
    }
    setSearchTerm("");
  };

  const removeDep = (id) => {
    onChange(selectedIds.filter((sid) => sid !== id));
  };

  const atLimit = selectedIds.length >= MAX_DEPS;
  const typing = searchTerm.trim() !== debouncedTerm;

  let emptyMessage = searchTerm ? "No matching jobs found" : "No available jobs";
  if (isError) emptyMessage = "Could not load jobs. Try again.";

  return (
    <div ref={containerRef} className="relative">
      <label className="block text-xs font-medium text-gray-500 dark:text-gray-400 mb-1">
        Depends On (optional)
      </label>

      {/* Selected chips */}
      <div className="flex flex-wrap gap-1.5 mb-1.5">
        {selectedIds.map((id) => {
          const name = knownJobs[id]?.name;
          return (
            <span
              key={id}
              className="inline-flex items-center gap-1 px-2.5 py-1 rounded-full text-xs font-medium bg-blue-50 dark:bg-blue-900/30 text-blue-700 dark:text-blue-400 border border-blue-200 dark:border-blue-800"
            >
              #{id}{name ? ` ${name}` : ""}
              <button
                type="button"
                onClick={() => removeDep(id)}
                className="ml-0.5 hover:text-blue-900 dark:hover:text-blue-200"
                aria-label={`Remove dependency on ${name || `job #${id}`}`}
              >
                &times;
              </button>
            </span>
          );
        })}
      </div>

      {/* Search input */}
      {!atLimit && (
        <input
          type="text"
          placeholder={selectedIds.length === 0 ? "Search jobs to add dependency..." : "Add another dependency..."}
          value={searchTerm}
          maxLength={100}
          onChange={(e) => setSearchTerm(e.target.value)}
          onFocus={() => setIsOpen(true)}
          className="w-full border border-gray-300 dark:border-gray-700 bg-white dark:bg-gray-800 text-gray-900 dark:text-white p-2 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
        />
      )}

      {atLimit && (
        <p className="text-xs text-gray-500 dark:text-gray-400">
          Maximum {MAX_DEPS} dependencies reached
        </p>
      )}

      {/* Dropdown */}
      {isOpen && !atLimit && (
        <div className="absolute z-20 mt-1 w-full bg-white dark:bg-gray-800 border border-gray-200 dark:border-gray-700 rounded-lg shadow-lg max-h-48 overflow-y-auto">
          {(typing || isFetching) && availableJobs.length === 0 ? (
            <p className="p-3 text-sm text-gray-500 dark:text-gray-400">Searching…</p>
          ) : availableJobs.length === 0 ? (
            <p className="p-3 text-sm text-gray-500 dark:text-gray-400">{emptyMessage}</p>
          ) : (
            <>
              {availableJobs.map((j) => (
                <button
                  key={j.id}
                  type="button"
                  onClick={() => addDep(j)}
                  className="w-full text-left px-3 py-2 text-sm hover:bg-gray-50 dark:hover:bg-gray-700 text-gray-700 dark:text-gray-300 border-b border-gray-100 dark:border-gray-700 last:border-0"
                >
                  <span className="font-medium text-gray-500 dark:text-gray-400">#{j.id}</span>{" "}
                  {j.name}
                </button>
              ))}
              {results.length >= SEARCH_LIMIT && (
                <p className="px-3 py-2 text-xs text-gray-400 dark:text-gray-500">
                  Showing the {SEARCH_LIMIT} most recent matches. Type to narrow down.
                </p>
              )}
            </>
          )}
        </div>
      )}
    </div>
  );
}
