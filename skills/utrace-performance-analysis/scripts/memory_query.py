"""Query adjacent memory bookmarks in one analysis, or regroup a completed export."""
import argparse
import csv
import os
from collections import defaultdict
from pathlib import Path
import subprocess


def build_reader(engine, out):
    src = engine / 'Source'
    target = engine / 'Intermediate/Build/Win64/x64/UnrealInsights/Development'
    module = target / 'UnrealInsights'
    inputs = (module / 'Module.UnrealInsights.cpp.obj.rsp').read_text(encoding='utf-8-sig').splitlines()
    link = (target / 'UnrealInsights.exe.rsp').read_text(encoding='utf-8-sig').splitlines()
    libs = [Path(line.split(':', 1)[1].strip('"')) for line in link if line.upper().startswith('/LIBPATH:')]
    tools = next((p.parent.parent / 'bin/Hostx64/x64' for p in libs
                  if (p.parent.parent / 'bin/Hostx64/x64/cl.exe').is_file()), None)
    sdk = next((p.parents[3] / 'bin' / p.parents[1].name / 'x64' for p in libs
                if p.parent.name.lower() == 'um'), None)
    if tools is None or sdk is None or not (sdk/'mt.exe').is_file():
        raise RuntimeError('The compiler or Windows SDK in the Insights target response files is unavailable.')
    env = os.environ.copy()
    env['PATH'] = os.pathsep.join([str(tools), str(sdk), env['PATH']])
    source = Path(__file__).with_name('memory_query.cpp').resolve()
    obj = out / 'memory_query.obj'
    exe = out / 'UnrealInsights.exe'
    cc = [line for line in inputs if 'Module.UnrealInsights.cpp"' not in line and
          not line.startswith(('/Fo', '/sourceDependencies'))]
    cc.extend([f'"{source}"', f'/Fo"{obj}"'])
    # Keep the target's input libraries and resources; all link outputs stay in out.
    ld = [line for line in link if 'Module.UnrealInsights.cpp.obj"' not in line and
          not line.upper().startswith(('/OUT:', '/PDB:', '/DEBUG', '/IMPLIB:', '/MAP', '/ILK:'))]
    ld.extend([f'"{obj}"', f'"{target}/TraceServices/UnrealInsights-TraceServices.lib"', f'/OUT:"{exe}"'])
    for tool, args in [('cl',cc), ('link',ld)]:
        rsp = out / (tool + '.rsp')
        rsp.write_text('\n'.join(args) + '\n', encoding='utf-16')
        subprocess.run([str(tools / (tool+'.exe')), '@'+str(rsp)], cwd=src, env=env, check=True)
    return exe


def capture(engine, trace, out, names):
    if not trace.is_file():
        raise ValueError(f'Trace does not exist: {trace}')
    if len(names) < 2 or len(set(names)) != len(names) or any(not n or '\n' in n or '\r' in n for n in names):
        raise ValueError('Supply at least two distinct, nonempty bookmark names in chronological order.')
    out.mkdir(parents=True, exist_ok=False)
    (out / 'markers.txt').write_text('\n'.join(names)+'\n', encoding='utf-8-sig')
    binary = engine/'Binaries/Win64'
    exe = build_reader(engine, out)
    env = os.environ.copy()
    env['PATH'] = str(binary) + os.pathsep + env['PATH']
    command = (f'"{exe}" -OpenTraceFile="{trace}" -tables="{out}" -basedir="{binary}" '
               f'-ABSLOG="{out / "analysis.log"}" -NoUI -AutoQuit -unattended -nosplash -NoCrashDialog')
    subprocess.run(command, cwd=binary, env=env, check=True)
    if not (out/'query.done').is_file():
        raise RuntimeError(f'Incomplete query. Check exact bookmark names, order and duplicates in {out}/bookmarks.tsv, '
                           f'and allocation availability and errors in {out}/analysis.log.')


def table(path):
    with path.open(encoding='utf-8-sig') as f:
        for line in f:
            yield line.rstrip('\r\n').split('\t')


def summarize(out, families):
    if not (out/'query.done').is_file():
        raise ValueError('A completed native export is required.')
    names = (out/'markers.txt').read_text(encoding='utf-8-sig').splitlines()
    symbols = {}
    for stack_id, *frames in table(out/'stacks.tsv'):
        symbols[stack_id] = {f.partition(':')[2] for f in frames}
    result = out/'breakdown.csv'
    temp = result.with_suffix('.tmp')
    with temp.open('w', newline='', encoding='utf-8-sig') as f:
        w = csv.writer(f)
        w.writerow(['A','B','root_heap_id','root_heap','group','name','growth_bytes','decline_bytes',
                    'net_bytes','growth_count','decline_count'])
        for i, (a,b) in enumerate(zip(names,names[1:]), 1):
            groups = defaultdict(lambda: [0,0,0,0])
            for sign,size,heap_id,heap,tag,pkg,asset,cls,sid in table(out/f'interval-{i}.tsv'):
                direction = {'1':0,'-1':1}[sign]
                value = int(size)
                dims = [('heap',''),('tag',tag),('package',pkg.casefold()),('asset in package',pkg.casefold()+' | '+asset.casefold()),
                        ('class',cls),('stack_id',sid)]
                dims.extend(('stack contains',name) for name in families if name in symbols.get(sid, ()))
                for group,key in dims:
                    acc = groups[heap_id,heap,group,key]
                    acc[direction] += value
                    acc[2+direction] += 1
            for (heap_id,heap,group,key),(growth,decline,adds,frees) in sorted(groups.items()):
                w.writerow([a,b,heap_id,heap,group,key,growth,decline,growth-decline,adds,frees])
    temp.replace(result)
    print(result)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest='mode', required=True)
    query=sub.add_parser('query', help='Windows source checkout with a built modular UnrealInsights target')
    query.add_argument('--engine',type=Path,required=True,help='Engine directory containing Source and Binaries')
    query.add_argument('--trace',type=Path,required=True)
    query.add_argument('--markers',nargs='+',required=True)
    group=sub.add_parser('summarize',help='regroup existing signed allocation rows')
    for command in [query,group]:
        command.add_argument('--out',required=True,type=Path)
        command.add_argument('--frame',action='append',default=[],help='exact resolved function name; repeatable')
    args=p.parse_args()
    out=args.out.resolve()
    if args.mode=='query':
        capture(args.engine.resolve(),args.trace.resolve(),out,args.markers)
    summarize(out,list(dict.fromkeys(args.frame)))


if __name__=='__main__':
    main()
