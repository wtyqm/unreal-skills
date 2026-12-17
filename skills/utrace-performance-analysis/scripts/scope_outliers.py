"""Find long instances of one CPU timer and attribute their excess against comparable instances."""
import argparse
import bisect
import csv
import json
import math
import statistics
import subprocess
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

from insights_export import EVENT_COLUMNS, build_cmdline, find_insights, tail_of_log


def percentile(values, fraction):
    pos = (len(values)-1)*fraction
    low = math.floor(pos)
    return values[low] + (values[math.ceil(pos)]-values[low])*(pos-low)


def token(text):
    if any(c in text for c in '"\r\n'):
        raise ValueError('Insights token contains a quote or newline')
    return f'"{text}"'


def export_command(path, thread, timers, start=None, end=None):
    cmd = f'TimingInsights.ExportTimingEvents {token(path.as_posix())} -columns={EVENT_COLUMNS} {token("-threads="+thread)}'
    if timers:
        cmd += ' '+token('-timers='+','.join(timers))
    if start is not None:
        # Insights parses these bounds through float on some engine versions.
        pad=max(.000002,max(abs(start),abs(end))*2**-22)
        cmd += f' -startTime={max(0,start-pad):.9f} -endTime={end+pad:.9f}'
    return cmd


def batch(exe, trace, tmp, label, exports):
    response = tmp/(label+'.rsp')
    response.write_text('\n'.join(exports.values())+'\n',encoding='utf-8-sig')
    log = tmp/(label+'.log')
    result = subprocess.run(build_cmdline(exe,str(trace),str(log),'@='+response.as_posix()),timeout=1800)
    if result.returncode or any(not p.is_file() or not p.stat().st_size for p in exports):
        raise ValueError(f'Incomplete export. See {log}\n{tail_of_log(log)}')


def read(path):
    with path.open(encoding='utf-8-sig',newline='') as f:
        for row in csv.DictReader(f):
            yield row


def bounds(row):
    return float(row['StartTime']),float(row['EndTime'])


def write(path,columns,rows):
    with path.open('w',newline='',encoding='utf-8-sig') as f:
        w=csv.DictWriter(f,columns,extrasaction='ignore')
        w.writeheader()
        w.writerows(rows)


def stage_times(stages, root, names):
    # Charge nested stages to the innermost selected stage, once per unit of time.
    a,b=bounds(root)
    amounts={name:0.0 for name in names}
    stack=[]
    for x,y,depth,name in sorted(stages,key=lambda r:(r[0],r[2],-r[1])):
        while stack and (stack[-1][2]>=depth or stack[-1][1]<=x or stack[-1][1]<y):
            stack.pop()
        duration=(y-x)*1000
        amounts[name]+=duration
        if stack:
            amounts[stack[-1][3]]-=duration
        stack.append((x,y,depth,name))
    amounts['Other']=(b-a)*1000-sum(amounts.values())
    return amounts


def detail(path, root, names, primary):
    a,b=bounds(root)
    level=int(root['Depth'])
    stack=[]
    totals=Counter()
    calls=Counter()
    for row in read(path):
        x,y=bounds(row)
        d=int(row['Depth'])
        if row['ThreadId']!=root['ThreadId'] or d<=level or x<a or y>b:
            continue
        while stack and (stack[-1][0]>=d or stack[-1][3]<=x or stack[-1][3]<y):
            stack.pop()
        name=row['TimerName']
        stage=name if name in names else (stack[-1][2] if stack else 'Other')
        wall=(y-x)*1000
        if stage==primary:
            totals[name]+=wall
            calls[name]+=1
        if stack and stack[-1][2]==primary:
            totals[stack[-1][1]]-=wall
        stack.append((d,name,stage,y))
    return [(name,calls[name],round(cost,4)) for name,cost in totals.most_common(5) if cost>0]


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--trace',type=Path,required=True)
    p.add_argument('--event',required=True,help='one exact timer name')
    p.add_argument('--thread',default='GameThread',help='one exact Insights thread')
    p.add_argument('--stages',default='',help='comma-separated exact descendant timer names')
    p.add_argument('--threshold-ms',type=float,help='strict > override; default Q3 + 1.5 IQR')
    p.add_argument('--baseline',nargs=2,type=float,metavar=('START','END'),help='reference interval, in seconds')
    p.add_argument('--out-dir',type=Path,required=True)
    p.add_argument('--work-dir',type=Path,help='parent for a fresh audit directory with response files, logs and exports')
    p.add_argument('--insights')
    args=p.parse_args()
    names=list(dict.fromkeys(filter(None,(x.strip() for x in args.stages.split(',')))))
    if (args.event in names or 'Other' in names or
            any(any(c in x for c in '*?,') for x in [args.thread,args.event,*names])):
        p.error('Use exact thread/event/stage names; Other is a reserved stage')
    if args.baseline and not args.baseline[0]<args.baseline[1]:
        p.error('--baseline needs an increasing interval')
    if args.threshold_ms is not None and not math.isfinite(args.threshold_ms):
        p.error('threshold must be finite')
    exe=find_insights(args.insights)
    if not exe or not args.trace.is_file():
        p.error('Trace or UnrealInsights executable not found')
    out=args.out_dir.resolve()
    out.mkdir(parents=True,exist_ok=True)
    parent=(args.work_dir or out).resolve()
    parent.mkdir(parents=True,exist_ok=True)
    tmp=Path(tempfile.mkdtemp(prefix='scope-',dir=parent))
    events=tmp/'selected.csv'
    batch(exe,args.trace,tmp,'select',{events:export_command(events,args.thread,[args.event,*names])})
    roots=[]
    stages=[]
    dropped=0
    for row in read(events):
        if row['ThreadName']!=args.thread:
            continue
        a,b=bounds(row)
        wall=float(row['Duration'])
        if not all(map(math.isfinite,(a,b,wall))) or b<a or wall<0:
            dropped+=int(row['TimerName']==args.event)
            continue
        if row['TimerName']==args.event:
            roots.append(row)
        elif row['TimerName'] in names:
            stages.append(row)
    if not roots:
        raise ValueError(f'No complete {args.event!r} on {args.thread!r}. See {events}')
    roots.sort(key=lambda r:(int(r['ThreadId']),float(r['StartTime']),int(r['Depth'])))
    per_thread=defaultdict(list)
    for row in stages:
        a,b=bounds(row)
        per_thread[row['ThreadId']].append((a,b,int(row['Depth']),row['TimerName']))
    starts={}
    for tid,items in per_thread.items():
        items.sort()
        starts[tid]=[item[0] for item in items]
    amounts=[]
    for root in roots:
        a,b=bounds(root)
        tid=root['ThreadId']
        positions=starts.get(tid,[])
        items=per_thread[tid][bisect.bisect_left(positions,a):bisect.bisect_right(positions,b)]
        inside=[item for item in items if item[1]<=b and item[2]>int(root['Depth'])]
        amounts.append(stage_times(inside,root,names))
    vals=[float(r['Duration'])*1000 for r in roots]
    population=sorted(vals)
    ref=[i for i,r in enumerate(roots) if not args.baseline or
         args.baseline[0]<=bounds(r)[0]<=bounds(r)[1]<=args.baseline[1]]
    if not ref:
        raise ValueError('No complete reference events')
    reference=sorted(vals[i] for i in ref)
    q1,q3=percentile(reference,.25),percentile(reference,.75)
    fence=q3+1.5*(q3-q1)
    limit=args.threshold_ms if args.threshold_ms is not None else fence
    selected=[i for i,v in enumerate(vals) if v>limit]
    normal=ref if args.baseline else [i for i in ref if vals[i]<=limit]
    medians={k:statistics.median(amounts[i][k] for i in normal) for k in [*names,'Other']} if normal else {}
    exports={tmp/f'event-{i+1}.csv':export_command(tmp/f'event-{i+1}.csv',args.thread,[],*bounds(roots[i])) for i in selected}
    if exports:
        batch(exe,args.trace,tmp,'windows',exports)
    rows=[]
    spikes=[]
    for i,root in enumerate(roots):
        row=dict(root,Sample=i+1,Wall_ms=round(vals[i],6),**{k:round(v,4) for k,v in amounts[i].items()})
        rows.append(row)
        if vals[i]<=limit:
            continue
        delta={k:amounts[i][k]-v for k,v in medians.items()}
        primary=max(delta,key=delta.get) if delta else max(amounts[i],key=amounts[i].get)
        costs=detail(tmp/f'event-{i+1}.csv',root,names,primary)
        spikes.append(dict(row,PrimaryStage=primary,StageExcess_ms=round(delta[primary],4) if delta else None,
                           TopSelf_ms=json.dumps(costs,ensure_ascii=False)))
    cols=['Sample',*EVENT_COLUMNS.split(','),'Wall_ms',*names,'Other']
    write(out/'instances.csv',cols,rows)
    write(out/'outliers.csv',cols+['PrimaryStage','StageExcess_ms','TopSelf_ms'],sorted(spikes,key=lambda r:-r['Wall_ms']))
    stats=dict(event=args.event,thread=args.thread,count=len(roots),incomplete=dropped,
               mean_ms=statistics.mean(vals),median_ms=statistics.median(vals),
               p95_ms=percentile(population,.95),p99_ms=percentile(population,.99),max_ms=max(vals),
               q1_reference_ms=q1,q3_reference_ms=q3,tukey_ms=fence,threshold_ms=limit,
               above_threshold=len(selected),stage_baseline_count=len(normal),stage_medians_ms=medians,
               stage_counts=dict(Counter(r['PrimaryStage'] for r in spikes)),audit_dir=str(tmp))
    (out/'summary.json').write_text(json.dumps(stats,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(stats,ensure_ascii=False))


if __name__=='__main__':
    try:
        main()
    except (OSError,ValueError,subprocess.TimeoutExpired) as exc:
        raise SystemExit(str(exc))
