import { useEffect, useId, useRef, useState } from "react";
import { apiJson } from "../api";

const weekdays = ["一", "二", "三", "四", "五", "六", "日"];

function monthOffset(month: string, step: number): string {
  const date = new Date(`${month}-01T00:00:00Z`);
  date.setUTCMonth(date.getUTCMonth() + step);
  return date.toISOString().slice(0, 7);
}

export default function TradingDatePicker({
  label, market, purpose, value, anchorDate, minDate, maxDate, disabled, onChange,
}: {
  label: string;
  market: "CN" | "US";
  purpose: "advance" | "reset";
  value: string;
  anchorDate?: string;
  minDate?: string;
  maxDate?: string;
  disabled?: boolean;
  onChange: (date: string) => void;
}) {
  const panelId = useId();
  const trigger = useRef<HTMLButtonElement>(null);
  const [month, setMonth] = useState("");
  const [result, setResult] = useState<{ url: string; dates: Set<string>; error?: string }>();
  const minMonth = minDate?.slice(0, 7) ?? "0001-01";
  const maxMonth = maxDate?.slice(0, 7);
  const singleMonth = minMonth === maxMonth;
  const url = month ? `/api/paper/trading-dates?month=${month}-01&market=${market}&purpose=${purpose}` : "";

  useEffect(() => {
    if (!url || disabled) return;
    const controller = new AbortController();
    void apiJson<{ dates: string[] }>(url, { signal: controller.signal })
      .then(({ dates }) => {
        if (!controller.signal.aborted) setResult({ url, dates: new Set(dates) });
      })
      .catch((err: unknown) => {
        if (!controller.signal.aborted) {
          setResult({ url, dates: new Set(), error: err instanceof Error ? err.message : "交易日加载失败。" });
        }
      });
    return () => controller.abort();
  }, [url, disabled]);

  const open = Boolean(month) && !disabled;
  const current = result?.url === url ? result : undefined;
  const firstDay = open ? new Date(`${month}-01T00:00:00Z`) : null;
  const padding = firstDay ? (firstDay.getUTCDay() + 6) % 7 : 0;
  const lastDay = firstDay ? new Date(firstDay) : null;
  if (lastDay) lastDay.setUTCMonth(lastDay.getUTCMonth() + 1, 0);

  const close = () => {
    setMonth("");
    trigger.current?.focus();
  };

  const select = (date: string) => {
    onChange(date);
    close();
  };

  return (
    <div className="field trading-date-picker" onKeyDown={(event) => {
      if (event.key === "Escape" && open) {
        event.preventDefault();
        event.stopPropagation();
        close();
      }
    }}>
      <span>{label}</span>
      <button className="input trading-date-trigger" type="button" ref={trigger} disabled={disabled}
        aria-label={value ? `${label}：${value}` : label} aria-expanded={open} aria-controls={open ? panelId : undefined}
        onClick={() => {
          if (open) close();
          else {
            setResult(undefined);
            const initialMonth = (value || anchorDate || maxDate || new Date().toISOString()).slice(0, 7);
            setMonth(initialMonth < minMonth ? minMonth : maxMonth && initialMonth > maxMonth ? maxMonth : initialMonth);
          }
        }}>
        <span>{value || (purpose === "reset" ? "使用最近有行情的交易日" : "选择交易日")}</span>
        <span aria-hidden="true">▾</span>
      </button>
      {open && (
        <div id={panelId} className="trading-date-panel" role="group" aria-label={`${label}日历`}>
          {singleMonth ? (
            <strong className="trading-date-month-label">{month.slice(0, 4)} 年 {Number(month.slice(5))} 月</strong>
          ) : <div className="trading-date-month">
            <button className="btn-mini" type="button" aria-label="上个月" disabled={month <= minMonth}
              onClick={() => setMonth(monthOffset(month, -1))}>‹</button>
            <input className="input" type="month" aria-label="日历月份" value={month} min={minMonth} max={maxMonth}
              onChange={(event) => {
                const next = event.target.value;
                if (/^\d{4}-\d{2}$/.test(next) && event.target.validity.valid) setMonth(next);
              }} />
            <button className="btn-mini" type="button" aria-label="下个月" disabled={Boolean(maxMonth && month >= maxMonth)}
              onClick={() => setMonth(monthOffset(month, 1))}>›</button>
          </div>}
          <div className="trading-date-grid" aria-busy={!current}>
            {weekdays.map((day) => <span key={day} className="trading-date-weekday">{day}</span>)}
            {Array.from({ length: padding }, (_, index) => <span key={`empty-${index}`} aria-hidden="true" />)}
            {Array.from({ length: lastDay?.getUTCDate() ?? 0 }, (_, index) => {
              const day = index + 1;
              const date = `${month}-${String(day).padStart(2, "0")}`;
              const available = current?.dates.has(date) && (!minDate || date >= minDate) && (!maxDate || date <= maxDate);
              return <button key={date} className="trading-date-day" type="button" aria-label={date}
                aria-pressed={value === date} disabled={!available} onClick={() => select(date)}>{day}</button>;
            })}
          </div>
          {!current && <div role="status">正在加载交易日…</div>}
          {current?.error && <div className="err" role="alert">{current.error}</div>}
          {current && !current.error && !current.dates.size && <div role="status">本月暂无可选交易日。</div>}
          {purpose === "reset" && value && <button className="btn-mini" type="button" onClick={() => select("")}>使用最近交易日</button>}
        </div>
      )}
    </div>
  );
}
