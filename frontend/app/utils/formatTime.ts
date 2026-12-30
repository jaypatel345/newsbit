import { formatDistanceToNow } from "date-fns";

const ONE_DAY_MS = 24 * 60 * 60 * 1000;

/**
 * Formats an article's original publish time (never fetch/scrape time):
 * relative ("5m ago") within the last 24h, absolute date beyond that.
 */
export function formatArticleTime(dateString: string): string {
  const date = new Date(dateString);
  if (isNaN(date.getTime())) return "";

  const diffMs = Date.now() - date.getTime();

  if (diffMs < ONE_DAY_MS) {
    return formatDistanceToNow(date, { addSuffix: true });
  }

  const sameYear = date.getFullYear() === new Date().getFullYear();
  return date.toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    year: sameYear ? undefined : "numeric",
  });
}

const INDIA_TIME_ZONE = "Asia/Kolkata";

/** e.g. "15 December 2026", always as the date in India. */
export function formatNewsDate(value: string | Date): string {
  return new Intl.DateTimeFormat("en-GB", {
    day: "numeric",
    month: "long",
    year: "numeric",
    timeZone: INDIA_TIME_ZONE,
  }).format(new Date(value));
}

/** Whether news may be called "today's": same calendar day in India as now. */
export function isTodayInIndia(value: string | Date): boolean {
  return formatNewsDate(value) === formatNewsDate(new Date());
}

/** The most recent publish time in a list of stories, if there is one. */
export function newestPublishedAt(
  stories: { published_at: string }[] | undefined,
): string | undefined {
  return stories
    ?.map((story) => story.published_at)
    .reduce<string | undefined>(
      (newest, date) =>
        !newest || new Date(date) > new Date(newest) ? date : newest,
      undefined,
    );
}
