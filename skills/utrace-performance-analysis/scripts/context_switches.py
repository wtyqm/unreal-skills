"""Intersect Insights timing events with Windows platform slices (UE transport 4, protocol 7)."""
import argparse
import bisect
import csv
import ctypes
import math
import os
import struct
from collections import defaultdict
from pathlib import Path

from insights_export import find_insights


def read_streams(trace, wanted, decode):
    streams = {}
    with trace.open('rb') as f:
        if f.read(4) != b'2CRT':
            raise ValueError('Unsupported trace header')
        f.read(struct.unpack('<H', f.read(2))[0])
        if f.read(2) != bytes([4, 7]):
            raise ValueError('This reader supports transport 4 / protocol 7')
        while header := f.read(4):
            size, flags = struct.unpack('<HH', header)
            if size < 4:
                raise ValueError('Invalid packet length')
            data = f.read(size - 4)
            if len(data) != size - 4:
                raise ValueError('Truncated packet')
            tid = flags & 0x3fff
            if tid not in wanted or (flags & 0x4000 and tid not in streams):
                continue
            if flags & 0x8000:
                size, = struct.unpack_from('<H', data)
                data = decode(data[2:], size)
            streams.setdefault(tid, bytearray()).extend(data)
    return streams


def important(stream):
    pos = 0
    while pos < len(stream):
        uid, size = struct.unpack_from('<HH', stream, pos)
        pos += 4
        if pos + size > len(stream):
            raise ValueError('Incomplete important event')
        yield uid, stream[pos:pos + size]
        pos += size


def definitions(stream):
    result = {}
    for _, body in important(stream):
        uid, count, flags, logger_len, event_len = struct.unpack_from('<HBBBB', body)
        start = 6 + 8 * count
        name = bytes(body[start:start + logger_len + event_len]).decode()
        pos = start + logger_len + event_len
        fields = {}
        for i in range(count):
            family, offset, size, _, length = struct.unpack_from('<BxHHBB', body, 6 + 8*i)
            if family != 2:
                fields[bytes(body[pos:pos+length]).decode()] = (offset, size, i)
                pos += length
        result[uid] = name, flags, fields
    return result


def field(data, fields, key):
    pos, size, _ = fields[key]
    return int.from_bytes(data[pos:pos + size], 'little')


def aux(data, pos, important_event=False):
    values = defaultdict(bytearray)
    marker, terminal = (1, 3) if important_event else (2, 6)
    while pos < len(data) and data[pos] == marker:
        bits, = struct.unpack_from('<I', data, pos)
        size = bits >> 13
        pos += 4
        values[(bits >> 8) & 31].extend(data[pos:pos+size])
        pos += size
    if pos >= len(data) or data[pos] != terminal:
        raise ValueError('Invalid auxiliary event terminator')
    return values, pos + 1


def read_capture(trace, binary_dir, events, include_occupants):
    dll = binary_dir / 'CmdLink-TraceLog.dll'
    with os.add_dll_directory(str(binary_dir)):
        library = ctypes.CDLL(str(dll))
    native = getattr(library, '?Decode@Private@Trace@UE@@YAHPEBXHPEAXH@Z')
    native.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    scratch = ctypes.create_string_buffer(65536)

    def decompress(data, size):
        if native(data, len(data), scratch, size) != size:
            raise ValueError('UE TraceLog packet decompression failed')
        return scratch[:size]

    meta = read_streams(trace, {0, 1}, decompress)
    types = definitions(meta[0])
    system_ids = defaultdict(set)
    thread_names = defaultdict(set)
    sources = set()
    base = hz = None
    for uid, body in important(meta[1]):
        name, _, fields = types[uid]
        if name == '$TraceNewTrace':
            base, hz = (field(body, fields, k) for k in ('StartCycle', 'CycleFrequency'))
        if name == '$TraceThreadInfo':
            ue = field(body, fields, 'ThreadId')
            tid = field(body, fields, 'SystemId')
            values, _ = aux(body, max(o+s for o,s,_ in fields.values()), True)
            label = values[fields['Name'][2]].decode('utf-8', 'replace').rstrip('\0')
            if tid:
                system_ids[ue].add(tid)
                thread_names[tid].add(label)
            if label == 'PlatformEvents':
                sources.add(ue)
    if not hz or not any(t[0]=='PlatformEventContextSwitch' for t in types.values()):
        raise ValueError('No supported clock / PlatformEvent.ContextSwitch in this capture')
    if len(sources) != 1:
        raise ValueError('No unique PlatformEvents writer in this capture')
    source = next(iter(sources))
    stream = read_streams(trace, sources, decompress).get(source, bytearray())
    if not stream:
        raise ValueError('No platform scheduling data found')
    targets = {tid for e in events for tid in system_ids[e[0]]}
    running = defaultdict(list)
    occupants = defaultdict(list)
    owners = defaultdict(set)
    left = min(e[3] for e in events)
    right = max(e[4] for e in events)
    # Validate schema before using the fast fixed-layout decoder.
    for name, flags, fields in types.values():
        if name == 'PlatformEventContextSwitch':
            layout = {k:v[:2] for k,v in fields.items()}
            if flags != 4 or layout != {'StartTime':(0,8),'EndTime':(8,8),'ThreadId':(16,4),'CoreNumber':(20,1)}:
                raise ValueError('Unsupported context-switch layout')
    pos = 0
    while pos < len(stream):
        first = stream[pos]
        width = 2 if first & 1 else 1
        uid = int.from_bytes(stream[pos:pos+width], 'little') >> 1
        pos += width
        if uid not in types:
            raise ValueError(f'Unsupported protocol record {uid} on PlatformEvents stream')
        name, flags, fields = types[uid]
        if name == 'PlatformEventContextSwitch':
            x,y,tid,core = struct.unpack_from('<QQIB', stream, pos)
            pos += 21
            if y < x:
                raise ValueError('Reversed scheduling interval')
            a,b = (x-base)/hz, (y-base)/hz
            if tid in targets:
                running[tid].append((a,b,core))
            if include_occupants and a < right and b > left:
                occupants[core].append((a,b,tid))
            continue
        if name == '$TraceThreadTiming':
            # Each new TLS buffer can carry this fixed-size clock anchor.
            # PlatformEvent intervals already contain absolute cycle timestamps.
            layout = {key: value[:2] for key, value in fields.items()}
            if flags != 4 or layout != {'BaseTimestamp': (0, 8)} or pos + 8 > len(stream):
                raise ValueError('Unsupported ThreadTiming layout')
            pos += 8
            continue
        if name not in ('PlatformEventThreadName','PlatformEventStackSample'):
            raise ValueError(f'Unsupported mixed writer record {name}')
        if not flags & 4:
            pos += 3
        size = max(o+s for o,s,_ in fields.values())
        body = stream[pos:pos+size]
        pos += size
        values, pos = aux(stream, pos)
        if name == 'PlatformEventThreadName':
            tid = field(body,fields,'ThreadId')
            exe = values[fields['Name'][2]].decode('utf-16-le').rstrip('\0')
            owners[tid].add((field(body,fields,'ProcessId'), exe))
    return system_ids, thread_names, owners, running, occupants


class Timeline:
    def __init__(self, slices):
        self.slices = sorted(slices)
        self.ends = [y for x,y,_ in self.slices]
        if any(left[1] > right[0] for left,right in zip(self.slices,self.slices[1:])):
            raise ValueError('Overlapping scheduler slices on a thread/core')

    def clip(self, a, b):
        for i in range(bisect.bisect_right(self.ends,a), len(self.slices)):
            x,y,who = self.slices[i]
            if x >= b:
                break
            if y > a and x < y:
                yield max(a,x),min(b,y),who


def save(path, header, rows):
    path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('w',encoding='utf-8-sig',newline='') as f:
        writer = csv.writer(f)
        writer.writerow(header)
        writer.writerows(rows)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--trace',type=Path,required=True)
    p.add_argument('--events',type=Path,required=True,help='Insights timing events CSV from the same trace')
    p.add_argument('--timer',action='append',help='exact timer, repeatable')
    p.add_argument('--thread',help='exact Insights thread name')
    p.add_argument('--min-ms',type=float,default=0)
    p.add_argument('--binary-dir',type=Path,help='project Engine/Binaries/Win64')
    p.add_argument('--out',type=Path,required=True)
    p.add_argument('--segments',type=Path,help='optional per-event on/off intervals')
    p.add_argument('--occupants',type=Path,help='optional per-gap, per-core TID/process breakdown')
    p.add_argument('--min-gap-ms',type=float,default=1,help='minimum off-core gap for occupant export')
    args=p.parse_args()
    events=[]
    with args.events.open(encoding='utf-8-sig',newline='') as f:
        for row in csv.DictReader(f):
            a,b = float(row['StartTime']),float(row['EndTime'])
            if not (math.isfinite(a) and math.isfinite(b) and b>a):
                continue
            ue,thread,timer=int(row['ThreadId']),row['ThreadName'],row['TimerName']
            if (args.timer and timer not in args.timer) or (args.thread and args.thread!=thread):
                continue
            if float(row['Duration'])*1000 >= args.min_ms:
                events.append((ue,thread,timer,a,b))
    if not events:
        p.error('No matching complete timing events')
    exe=find_insights() if not args.binary_dir else None
    if not args.binary_dir and not exe:
        p.error('Pass --binary-dir pointing to the matching Windows build')
    binary=(args.binary_dir or Path(exe).parent).resolve()
    ids,names,owners,running,cores=read_capture(args.trace,binary,events,bool(args.occupants))
    threads={t:Timeline(v) for t,v in running.items()}
    cores={c:Timeline(v) for c,v in cores.items()}
    trace_ids=defaultdict(set)
    for trace_id, tids in ids.items():
        for system_tid in tids:
            trace_ids[system_tid].add(trace_id)
    summary,segments,usage=[],[],[]
    for ue,thread,timer,a,b in events:
        tid=next(iter(ids[ue])) if len(ids[ue])==1 else None
        timeline=threads.get(tid)
        key=[ue,thread,timer,a,b,tid]
        wall=(b-a)*1000
        if (not timeline or names[tid]!={thread} or trace_ids[tid]!={ue} or owners.get(tid)
                or a<timeline.slices[0][0]
                or b>timeline.slices[-1][1]):
            summary.append(key+[wall,None,None,None,'missing_mapping_or_coverage'])
            continue
        on=0.0
        gaps=[]
        cursor=a
        for x,y,c in timeline.clip(a,b):
            if x>cursor:
                gaps.append((cursor,x))
            if args.segments:
                segments.append(key+['on',x,y,(y-x)*1000,c])
            on+=(y-x)*1000
            cursor=y
        if cursor<b:
            gaps.append((cursor,b))
        for x,y in gaps:
            if args.segments:
                segments.append(key+['off',x,y,(y-x)*1000,None])
            if args.occupants and (y-x)*1000>=args.min_gap_ms:
                for c,core in sorted(cores.items()):
                    totals=defaultdict(float)
                    for l,h,other in core.clip(x,y):
                        totals[other]+=(h-l)*1000
                    for other,duration in sorted(totals.items(), key=lambda pair:-pair[1]):
                        game=names.get(other,set())
                        external=owners.get(other,set())
                        pid,exe=next(iter(external)) if len(external)==1 and not game else (None,'')
                        group='game' if game and not external else ('external' if pid else 'unknown')
                        usage.append(key+[x,y,c,other,duration,group,pid,exe,' / '.join(sorted(game))])
        summary.append(key+[wall,on,sum((y-x)*1000 for x,y in gaps),
                            max(((y-x)*1000 for x,y in gaps),default=0),'bracketed'])
    key_cols=['ThreadId','ThreadName','TimerName','StartTime','EndTime','SystemTid']
    save(args.out,key_cols+['Wall_ms','OnCPU_ms','OffCPU_ms','LongestOff_ms','Coverage'],summary)
    if args.segments:
        save(args.segments,key_cols+['State','SliceStart','SliceEnd','Duration_ms','Core'],sorted(segments,key=lambda r:(r[3],r[7])))
    if args.occupants:
        save(args.occupants,key_cols+['GapStart','GapEnd','Core','OccupantTid','CPU_ms','OwnerGroup','PID','Exe','UEThread'],usage)
    print(f'{len(summary)} events; {sum(r[-1]=="bracketed" for r in summary)} with scheduling coverage')


if __name__=='__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, struct.error) as exc:
        raise SystemExit(str(exc))
