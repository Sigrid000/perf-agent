import sys
from perfetto.trace_processor import TraceProcessor

tp = TraceProcessor(trace=sys.argv[1])
span = list(tp.query('select min(ts) mn, max(ts+dur) mx from slice'))[0]
print('trace span s', (span.mx - span.mn) / 1e9)
print('slices', list(tp.query('select count(*) c from slice'))[0].c)
print('threads with sched', list(tp.query('select count(distinct utid) c from sched'))[0].c)
print('freq samples', list(tp.query('select count(*) c from counter where name like "%freq%"'))[0].c)
print('gpu counters', list(tp.query('select name, count(*) c from counter group by name having name like "%gpu%" or name like "%mali%" limit 8')))
for r in tp.query('select name, dur from slice order by dur desc limit 5'):
    print('  long slice', r.name, round(r.dur / 1e6, 2), 'ms')
for r in tp.query('select p.name pname, count(*) c from slice s join thread_track tt on s.track_id=tt.id join thread t using(utid) join process p using(upid) group by p.name order by c desc limit 5'):
    print('  proc', r.pname, r.c)
