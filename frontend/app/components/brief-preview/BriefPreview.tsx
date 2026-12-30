"use client";
import { Reveal } from "@/app/components/motion/Reveal";
import { useState, useEffect, useRef } from "react";
import { useTodaySummary } from "@/app/hooks/useTodaySummary";
import ArticleSourceButton from "./ArticleSourceButton";
import SourcesButton from "./SourcesButton";
import { SummaryItem } from "@/types/todaySummary";
import ListenButton from "@/app/components/common/ListenButton";
import { BulletMarker } from "@/app/components/common/SummaryBullets";
import { getTodaysBriefAudioUrl } from "@/app/services/audio.service";
import { formatNewsDate, isTodayInIndia } from "@/app/utils/formatTime";

export default function BriefPreview() {
  const { data, isLoading, error } = useTodaySummary();
  const updatedAt = data?.updated_at;
  const isToday = !!updatedAt && isTodayInIndia(updatedAt);
  const [showSourcesPopup, setShowSourcesPopup] = useState(false);
  const popupRef = useRef<HTMLDivElement>(null);

  // Close popup when clicking outside
  useEffect(() => {
    const handleClickOutside = (event: MouseEvent) => {
      if (popupRef.current && !popupRef.current.contains(event.target as Node)) {
        setShowSourcesPopup(false);
      }
    };

    if (showSourcesPopup) {
      document.addEventListener('mousedown', handleClickOutside);
    }

    return () => {
      document.removeEventListener('mousedown', handleClickOutside);
    };
  }, [showSourcesPopup]);

  // Extract unique sources from summary items
  const sources = data?.summary
    ?.filter((item: string | SummaryItem): item is SummaryItem => typeof item === 'object' && !!item.source_name)
    .map((item: SummaryItem) => {
      // Extract homepage URL from article URL
      const getHomepageUrl = (url: string) => {
        try {
          const urlObj = new URL(url);
          return `${urlObj.protocol}//${urlObj.hostname}/`;
        } catch {
          return url;
        }
      };
      
      const homepageUrl = getHomepageUrl(item.article_url);
      let hostname = '';
      try {
        hostname = new URL(homepageUrl).hostname;
      } catch {
        hostname = homepageUrl;
      }
      
      return {
        url: homepageUrl,
        name: item.source_name,
        hostname: hostname,
      };
    })
    // Deduplicate sources by URL
    .filter((source, index, self) => 
      index === self.findIndex(s => s.url === source.url)
    ) || [];

  return (
    <section id="brief-preview" className="relative pt-40 sm:pt-52 pb-24 sm:pb-32 md:pb-40">
      {/* Decorative AI glow backdrop */}
      <div className="pointer-events-none absolute inset-0 overflow-hidden -z-10">
        <div className="absolute top-0 left-1/2 -translate-x-1/2 w-[28rem] h-[24rem] sm:w-[36rem] sm:h-[28rem] rounded-full bg-linear-to-br from-gray-400 via-gray-300 to-gray-200 opacity-[0.18] blur-3xl" />
      </div>

      {/* Header */}
      <Reveal className="mb-8 sm:mb-10 text-center">
        <h2 className="text-[26px] sm:text-[28px] md:text-[30px] font-semibold text-gray-900 mb-3">
          {updatedAt && !isToday ? "Latest Brief" : "Today's Brief"}
        </h2>
        <p className="text-[14px] sm:text-[15px] md:text-[16px] text-gray-500">
          {isToday
            ? `Understand today's biggest stories. ${formatNewsDate(updatedAt)}.`
            : updatedAt
              ? `Our most recent brief, from ${formatNewsDate(updatedAt)}.`
              : "Understand today's biggest stories."}
        </p>
      </Reveal>

      {/* Hero Card - glass card */}
      <Reveal delay={0.1} className="relative rounded-2xl sm:rounded-3xl border border-gray-200 p-4 sm:p-6" style={{ backgroundColor: "#F0F0EB" }}>
          {/* Corner control: listen to the whole brief read aloud. The recording
              says "today's brief", so it's only offered while that's true. */}
          {isToday && (
            <div className="absolute top-3 right-3 sm:top-4 sm:right-4">
              <ListenButton
                src={getTodaysBriefAudioUrl()}
                label="today's brief"
                variant="ai"
              />
            </div>
          )}

          {/* Preview Text - Bullet Points */}
          {isLoading ? (
            <div className="space-y-3 sm:space-y-4">
              {[1, 2, 3].map((i) => (
                <div key={i} className="flex items-start gap-3 pl-3">
                  <div className="flex-1 space-y-2">
                    <div className="h-4 bg-stone-200 rounded animate-pulse" />
                    <div className="h-4 bg-stone-200 rounded animate-pulse w-3/4" />
                  </div>
                </div>
              ))}
            </div>
          ) : error || !data?.summary?.length ? (
            <div className="text-center py-8 text-gray-500">Unable to load brief at this time.</div>
          ) : (
            <ul className="text-gray-700 text-sm leading-relaxed mb-2 sm:mb-3 space-y-3 sm:space-y-3.5 [--bullet-gap:12px] sm:[--bullet-gap:14px]">
              {data.summary.slice(0, 5).map((item: string | SummaryItem, index: number, items) => (
                <li key={index} className={`relative pl-5 ml-1 ${index === 0 ? 'mt-8' : ''}`}>
                  <BulletMarker last={index === items.length - 1} />
                  <div>
                    <span>{typeof item === 'string' ? item : item.text}</span>
                    {typeof item === 'object' && item.article_url && item.source_name && (
                      <ArticleSourceButton articleUrl={item.article_url} sourceName={item.source_name} />
                    )}
                  </div>
                </li>
              ))}
            </ul>
          )}

          {/* Footer with sources */}
          <div className="flex justify-end pt-2 sm:pt-3 relative">
            <div className="relative" ref={popupRef}>
              {sources.length > 0 && (
                <SourcesButton
                  sources={sources}
                  onClick={() => setShowSourcesPopup(!showSourcesPopup)}
                  isOpen={showSourcesPopup}
                />
              )}

              {/* Sources Popup - positioned above the button */}
              {showSourcesPopup && (
                <div
                  className="absolute bottom-full right-0 mb-2 p-3 bg-[#F0F0EB] rounded-xl border border-gray-200 shadow-xl shadow-black/5 z-10 min-w-[200px] animate-in fade-in slide-in-from-bottom-2 duration-200"
                >
                  <div className="flex items-center justify-between mb-2">
                    <h3 className="text-xs font-semibold text-gray-900">News Sources</h3>
                    <span className="text-[10px] text-gray-500">{sources.length} sources</span>
                  </div>
                  <div className="space-y-1">
                    {sources.map((source, index) => (
                      <a
                        key={index}
                        href={source.url}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="flex items-center gap-2 p-2 hover:bg-stone-100 rounded-lg transition-colors group"
                      >
                        <div className="w-6 h-6 rounded-full bg-stone-100 flex items-center justify-center shrink-0">
                          <img
                            src={`https://www.google.com/s2/favicons?domain=${new URL(source.url).hostname}&sz=24`}
                            alt={source.name}
                            className="w-4 h-4"
                            onError={(e) => {
                              const target = e.target as HTMLImageElement;
                              target.style.display = "none";
                            }}
                          />
                        </div>
                        <div className="flex-1 min-w-0">
                          <div className="text-xs font-medium text-gray-900 group-hover:text-black transition-colors truncate">
                            {source.name}
                          </div>
                          <div className="text-[10px] text-gray-500 truncate">
                            {new URL(source.url).hostname}
                          </div>
                        </div>
                        <svg
                          xmlns="http://www.w3.org/2000/svg"
                          width="14"
                          height="14"
                          viewBox="0 0 24 24"
                          fill="none"
                          stroke="currentColor"
                          strokeWidth="2"
                          strokeLinecap="round"
                          strokeLinejoin="round"
                          className="text-gray-400 group-hover:text-gray-900 transition-colors shrink-0"
                        >
                          <path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6" />
                          <polyline points="15 3 21 3 21 9" />
                          <line x1="10" y1="14" x2="21" y2="3" />
                        </svg>
                      </a>
                    ))}
                  </div>
                </div>
              )}
            </div>
          </div>
        </Reveal>
    </section>
  );
}
