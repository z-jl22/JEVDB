import { isSafeHttpUrl, type NewsItem } from "../api";

const SENTIMENT_LABELS = { positive: "正面", negative: "负面", neutral: "中性", insufficient: "信息不足" };

export default function NewsRow({ news, showSymbol = false, analysisNote, emptySentimentLabel = "待分析" }: {
  news: NewsItem;
  showSymbol?: boolean;
  analysisNote?: string;
  emptySentimentLabel?: string;
}) {
  const sentiment = news.sentiment_source === "keyword" && news.sentiment === "neutral" ? null : news.sentiment;
  const note = analysisNote ?? (news.sentiment_source === "model" ? "模型分析"
    : news.sentiment_source === "keyword" && sentiment ? "关键词判断" : "");
  return (
    <div className="news-item">
      <div className="news-title">
        {isSafeHttpUrl(news.url) ? (
          <a href={news.url.trim()} target="_blank" rel="noopener noreferrer">{news.title}</a>
        ) : news.title}
      </div>
      <div className="news-meta">
        {showSymbol && news.symbol && `${news.symbol} · `}
        {news.published_at || "—"} · {news.source || "JEVDB"} · {" "}
        <span className="news-sentiment" data-sentiment={sentiment || undefined}>
          {sentiment ? SENTIMENT_LABELS[sentiment] : emptySentimentLabel}
        </span>
        {note && ` · ${note}`}
      </div>
    </div>
  );
}
