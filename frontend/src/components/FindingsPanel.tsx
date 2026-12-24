import { Crosshair, Flag, RotateCcw, ShieldAlert } from 'lucide-react';
import type { Finding } from '../api/types';
import { formatFullTime } from '../lib/format';
import { EmptyState, JsonBlock, SeverityBadge } from './ui';

type Props = {
  findings: Finding[];
  onLocate: (spanId: string) => void;
  onFeedback?: (findingId: string, feedback: 'false_positive' | null) => Promise<void> | void;
};

export function FindingsPanel({ findings, onLocate, onFeedback }: Props) {
  if (!findings.length) return <EmptyState title="未发现风险" description="当前检测结果为空；重新检测后仍无发现时，此链路没有已识别风险。" />;
  return (
    <div className="divide-y divide-slate-100">
      {findings.map((finding) => {
        const falsePositive = finding.feedback === 'false_positive';
        return (
          <article key={finding.id} className={`p-5 ${falsePositive ? 'opacity-70' : ''}`}>
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div className="flex items-start gap-3">
                <span className={`mt-0.5 rounded-lg p-2 ${finding.severity === 'high' || finding.severity === 'critical' ? 'bg-red-50 text-red-600' : 'bg-orange-50 text-orange-600'}`}><ShieldAlert size={17} /></span>
                <div>
                  <div className="flex flex-wrap items-center gap-2">
                    <SeverityBadge severity={finding.severity} />
                    {falsePositive && <span className="badge border-slate-200 bg-slate-100 text-slate-600">误报</span>}
                    <span className="text-[10px] text-slate-400">{finding.category} · {finding.rule_code}</span>
                  </div>
                  <h3 className="mt-2 text-sm font-semibold text-ink-900">{finding.title}</h3>
                </div>
              </div>
              <div className="flex flex-wrap gap-2">
                {finding.span_id && <button className="btn-secondary h-8 px-2.5 text-xs" onClick={() => onLocate(finding.span_id!)}><Crosshair size={13} />定位 Span</button>}
                {onFeedback && (falsePositive
                  ? <button className="btn-secondary h-8 px-2.5 text-xs" onClick={() => void onFeedback(finding.id, null)}><RotateCcw size={13} />撤销误报</button>
                  : <button className="btn-secondary h-8 px-2.5 text-xs" onClick={() => void onFeedback(finding.id, 'false_positive')}><Flag size={13} />标记误报</button>)}
              </div>
            </div>
            <p className="mt-3 text-xs leading-6 text-slate-600">{finding.explanation}</p>
            {falsePositive && finding.feedback_note && <p className="mt-2 text-xs text-slate-500">误报备注：{finding.feedback_note}</p>}
            <details className="mt-3"><summary className="cursor-pointer text-xs font-medium text-slate-500 hover:text-teal-700">查看风险证据</summary><div className="mt-2"><JsonBlock value={finding.evidence} /></div></details>
            <p className="mt-3 text-[10px] text-slate-400">{finding.source} · {formatFullTime(finding.created_at)}</p>
          </article>
        );
      })}
    </div>
  );
}
