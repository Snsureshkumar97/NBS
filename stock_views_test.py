"""Offline fixtures. Extract production methods without account/config imports."""
import ast
import datetime as dt
from pathlib import Path
from types import SimpleNamespace as NS
import threading
import time
import unittest
from unittest.mock import patch
import stock_views as sv

ROOT = Path(__file__).parent
START = dt.datetime(2026,12,24,9,15,tzinfo=sv.IST)
PREV = START-dt.timedelta(days=1)
STEP = sv.STEP


def trading(day):
    return day.weekday()<5 and day.day!=25


def candle(t, o=100, h=105, l=95, c=100, v=10):
    return dict(ts=t, open=o, high=h, low=l, close=c, volume=v)


PRIOR = [candle(PREV+i*STEP) for i in range(75)]
BARS = [candle(START,100,110,90,98), candle(START+STEP,98,114,97,112,None),
        candle(START+2*STEP), candle(START+3*STEP,100,120,99,119),
        candle(START+4*STEP,119,120,80,85)]


real_session = sv.history_session


def load_methods(file, cls, names, env):
    tree = ast.parse((ROOT/file).read_text())
    body = next(n.body for n in tree.body if isinstance(n, ast.ClassDef) and n.name==cls)
    funcs = [n for n in body if isinstance(n,ast.FunctionDef) and n.name in names]
    exec(compile(ast.Module(funcs,type_ignores=[]),file,"exec"),env)
    return type(cls,(),{k:env[k] for k in names})


class Frame(list):
    def __init__(self, bars, at=START+5*STEP):
        super().__init__(bars)
        self.attrs = dict(requested=at.timestamp())

    def to_dict(self, kind):
        return list(self)


def wait_done(f):
    until=time.monotonic()+3
    while f.stock_refresh.running and time.monotonic()<until:
        time.sleep(.005)
    assert not f.stock_refresh.running


class Views(unittest.TestCase):
    def test_calendar(self):
        self.assertEqual(sv.sessions(START-STEP,trading)[0],PREV)
        self.assertEqual(sv.sessions(START,trading),(START,PREV,True))
        self.assertEqual(sv.sessions(START+dt.timedelta(days=4),trading)[1],START)
        self.assertFalse(sv.sessions(START+dt.timedelta(days=1),trading)[2])
        with patch.dict('sys.modules',main=NS(NSE_HOLIDAYS_BY_YEAR={2026:{}},is_nse_holiday=lambda d:False),
                        market_calendar=NS(years=lambda:set(),special_session=lambda d:None)):
            with self.assertRaisesRegex(ValueError,'2027'):
                sv.sessions(START.replace(year=2027,month=1,day=1))
            import market_calendar
            market_calendar.years=lambda:{2027}
            self.assertEqual(sv.sessions(START.replace(year=2027,month=1,day=1))[1].year,2026)
            market_calendar.special_session=lambda d:"Special"
            with self.assertRaisesRegex(ValueError,'Special'):
                sv.sessions(START)

    def test_causal(self):
        for i in range(6):
            a=sv.analyse(PRIOR+BARS[:i+1],START+i*STEP,START,PREV)
            if not i:
                self.assertNotIn('bars',a)
                continue
            self.assertEqual(len(a['bars']),i)
            self.assertEqual(bool(a['flips']),i==5)
            self.assertEqual(bool(a['zones']),i>=2)
            self.assertEqual(len(a['breaks']),2)
            for e in a['breaks']:
                self.assertTrue(e['ambiguous'])
                self.assertEqual(e['returned'],'09:30' if i>=3 else None)
        self.assertEqual(a['zones'][0],dict(side='Bull',origin='09:20',at='09:25',low=90,high=110,until='09:40'))
        self.assertEqual(a['flips'][0]['at'],'09:40')
        self.assertEqual(a['breaks'][0]['excursion'],15)
        self.assertEqual(a['breaks'][1]['volume'],10)

    def test_gap(self):
        a=sv.analyse(PRIOR+[candle(START,110,111,109,110,-1)], START+STEP, START, PREV)
        self.assertTrue(a['breaks'][0]['gap'])
        self.assertIsNone(a['breaks'][0]['volume'])
        self.assertFalse(sv.analyse(PRIOR+[candle(START)],START+STEP,START,PREV)['breaks'])
        self.assertIn('missing',sv.analyse(PRIOR[1:]+BARS,START+5*STEP,START,PREV))
        self.assertIn('Gap',sv.analyse(BARS[1:],START+5*STEP,START,PREV)['note'])

    def test_invalid(self):
        for b in [candle(START+STEP), candle(START,h=90),candle(START,c=float("nan")),
                  candle(START+dt.timedelta(seconds=1)),candle(START+2*STEP),candle(PREV)]:
            with self.assertRaises(ValueError):
                sv.analyse(PRIOR+[b],START+dt.timedelta(minutes=4),START,PREV) if b['ts']!=START else sv.analyse([b],START+STEP,START,PREV)

    def test_quote(self):
        st=load_methods('data_providers.py','KiteStreamer',['stock_tick'],{})()
        st._lock=threading.Lock()
        st.connected=True
        st._stock_connected_at=10
        st._prices={1:100,2:200}
        st._price_at={2:48}
        f=NS(streamer=st,eq_tokens={'A':1,'B':2})
        read=lambda:sv.quote(f,'A',50,True)
        self.assertIsNone(read())
        st._price_at[1]=15
        self.assertFalse(read()['live'])
        st._price_at[1]=49
        self.assertTrue(read()['live'])
        st.connected=False
        self.assertIsNone(read())
        st.connected=True
        st._stock_connected_at=49.5
        self.assertIsNone(read())
        st.stock_tick=lambda tok:(2,200,49)
        self.assertIsNone(read())

    def setUp(self):
        self.stop=threading.Event()
        self.calls=[]
        self.provider=NS(candles_for_token=self.fetch)
        self.env=dict(stock_views=sv,time=time,_stopping=self.stop,is_market_open=lambda *a:True,
                      now_ist=lambda:START,KiteDataProvider=lambda *a:self.provider,
                      user_kite=NS(token_for=lambda _:1,api_key_for=lambda _:1))
        self.cls=load_methods('feeds.py','Feed',['_load_history','constituent_history','warm_history'],self.env)
        session=patch.object(sv,"history_session",return_value=(START,True))
        session.start()
        self.addCleanup(session.stop)
        p=patch.object(sv,'PACER',sv.Pacer(spacing=.005))
        p.start()
        self.addCleanup(p.stop)

    def fetch(self,tok,interval,days):
        self.calls.append((tok,interval,days))
        return Frame(PRIOR+BARS)

    def feed(self,n=1):
        f=self.cls()
        f.market='nse_index'
        f._hist_cache={}
        f._HIST_TTL={'5minute':180}
        f.stock_refresh=sv.Refresh()
        f.key=str(n)
        f.email='fixture'
        f.eq_tokens={'A':n,'B':n+1}
        f.streamer=None
        f._ref=lambda:None
        return f

    def test_cold_and_depth(self):
        f=self.feed()
        release=threading.Event()
        self.provider.candles_for_token=lambda *a,**kw: (release.wait(2),self.fetch(*a,**kw))[1]
        def request():
            self.assertEqual(f.constituent_history('5minute',5,background=True),{})
        request()
        self.assertTrue(f.stock_refresh.running)
        for _ in range(10):
            request()
            self.assertEqual(f.constituent_history('5minute',5),{})
            sv.snapshot(f,['A'],START,trading)
        release.set()
        wait_done(f)
        self.assertEqual(len(self.calls),2)
        self.assertEqual(f.constituent_history('5minute',7,background=True),{})
        wait_done(f)
        self.assertEqual(f._hist_cache['5minute'][2],7)
        self.assertEqual(len(self.calls),4)

    def test_day_race(self):
        f=self.feed()
        def fetch(tok,interval,days):
            if interval=='5minute' and tok==2:
                raise ValueError()
            return self.fetch(tok,interval,days)
        self.provider.candles_for_token=fetch
        original=f._load_history
        def racing(*args,**kwargs):
            result=original(*args,**kwargs)
            day=threading.Thread(target=original,args=('day',400))
            day.start()
            day.join(timeout=1)
            self.assertEqual(len(f._hist_cache['day'][1]),2)
            return result
        f._load_history=racing
        self.assertEqual(len(f.constituent_history('5minute',5)),1)
        self.assertEqual(f._hist_missing,0)
        self.assertEqual(f.stock_refresh.failures,1)
        f.constituent_history('5minute',7)
        self.assertEqual(len(self.calls),3)

    def test_limit_and_stop(self):
        f=self.feed()
        def throttle(*a,**kw):
            self.calls.append(a)
            raise ValueError('429')
        self.provider.candles_for_token=throttle
        f.constituent_history('5minute',5,background=True)
        wait_done(f)
        self.assertGreater(f.stock_refresh.retry-time.monotonic(),295)
        for _ in range(5):
            f.constituent_history('5minute',5)
        self.assertEqual(len(self.calls),1)
        self.stop.set()
        self.assertFalse(self.feed().constituent_history('5minute',5))
        self.assertEqual(len(self.calls),1)

    def test_fifo(self):
        sv.PACER=sv.Pacer(4,.025)
        feeds=[self.feed(i*2) for i in range(5)]
        sv.PACER.next=time.monotonic()+.1
        for f in feeds:
            f.constituent_history('5minute',5,background=True)
        for f in feeds:
            wait_done(f)
        self.assertEqual(len(self.calls),8)
        self.assertEqual({t for t,_,_ in self.calls[:4]},{0,2,4,6})
        self.assertFalse(feeds[-1]._hist_cache)
        self.assertGreater(feeds[-1].stock_refresh.retry,time.monotonic())

    def test_four_feed_cadence(self):
        for i in range(4):
            f=self.feed()
            oldest=START+dt.timedelta(seconds=i*1.1)
            done=oldest+dt.timedelta(seconds=242)
            f._hist_cache['5minute']=(done.timestamp(),{'A':Frame(BARS[:1],oldest)},5)
            with patch.object(f.stock_refresh,'request') as req:
                read=lambda at:sv.snapshot(f,['A'],at,trading)
                self.assertIn('No completed',read(done)['rows'][0]['note'])
                req.assert_not_called()
                d=read(oldest+STEP)
                req.assert_called_once()
                self.assertTrue(d['rows'][0]['stale'])
                self.assertLess(d['now']-d['cached'],60)

    def test_atomic_four(self):
        # Four cold batches at 09:15. Advance a simulated process clock
        # through 224 slots per sweep without waiting eight real minutes.
        feeds=[self.feed(i) for i in range(4)]
        for f in feeds:
            f.eq_tokens={str(j):j for j in range(56)}
        now=[START]
        def fetch(tok,interval,days):
            return Frame(PRIOR+BARS[:int((now[0]-START)//STEP)+1])
        self.provider.candles_for_token=fetch
        permits=[threading.Semaphore(0) for _ in feeds]
        arrived=threading.Semaphore(0)
        def take(stop):
            i=int(threading.current_thread().name[-1])
            arrived.release()
            return permits[i].acquire(timeout=3)
        with patch.object(sv.PACER,'take',take), patch.object(time,'time',lambda:now[0].timestamp()):
            for sweep in range(3):
                now[0]=START+sweep*STEP
                for i,f in enumerate(feeds):
                    now[0]=START+sweep*STEP+dt.timedelta(seconds=i*1.1)
                    sv.snapshot(f,['0'],now[0],trading)
                    self.assertTrue(arrived.acquire(timeout=1))
                for j in range(56):
                    for i,f in enumerate(feeds):
                        now[0]=START+sweep*STEP+dt.timedelta(seconds=(4*j+i)*1.1)
                        permits[i].release()
                        if j<55:
                            self.assertTrue(arrived.acquire(timeout=1))
                            if j==54:
                                r=sv.snapshot(f,['0'],now[0],trading)['rows'][0]
                                self.assertTrue(r["stale"])
                                self.assertEqual(len(r.get('bars',[])),max(0,sweep-1))
                        else:
                            wait_done(f)
                            self.assertEqual(len(f._hist_cache['5minute'][1]),56)
                            r=sv.snapshot(f,['0'],now[0],trading)['rows'][0]
                            self.assertEqual(len(r.get('bars',[])),sweep)
                            self.assertEqual(r['stale'],sweep==0)

    def test_state_poll_lifecycle(self):
        # Execute the actual registry and touch/idle methods with inert workers.
        now=[0]
        created=[]
        env=dict(_lock=threading.RLock(),_feeds={},config=NS(DEFAULT_MARKET="nse_index"),
                 _settings={"mode":"kite"},IDLE_SECONDS=240,time=NS(time=lambda:now[0]))
        cls=load_methods("feeds.py","Feed",["touch","_idle"],env)
        def create(key,email,market):
            f=cls()
            f.key=key
            f.thread=NS(is_alive=lambda:True)
            f.streamer=f.ai=None
            created.append(f)
            return f
        env["Feed"]=create
        tree=ast.parse((ROOT/"feeds.py").read_text())
        defs=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in ("_key_for","for_user")]
        exec(compile(ast.Module(defs,type_ignores=[]),"feeds.py","exec"),env)
        def read(start=False):
            return env["for_user"]("fixture","nse_index",start=start)
        self.assertIsNone(read())
        for second in range(0,600,3):
            now[0]=second
            state=read(True)
            if second%15==0:
                self.assertIs(state,read())
                self.assertFalse(state._idle())
        self.assertEqual(len(created),1)
        now[0]+=241
        self.assertTrue(state._idle())
        del env["_feeds"][state.key]
        self.assertIsNone(read())
        self.assertIsNot(read(True),state)
        self.assertEqual(len(created),2)

    def test_shutdown_and_replacement(self):
        f=self.feed()
        sv.PACER.next=time.monotonic()+5
        f.constituent_history("5minute",5,background=True)
        other=self.feed()
        other.constituent_history("5minute",5,background=True)
        self.assertFalse(other.stock_refresh.running)
        self.stop.set()
        wait_done(f)
        self.assertFalse(self.calls)
        self.assertFalse(sv.PACER.active)
        self.assertFalse(sv.PACER.queue)

    def test_pandas(self):
        try:
            import pandas as pd
        except ImportError:
            self.skipTest("pandas unavailable")
        f=self.feed()
        df=pd.DataFrame(PRIOR+BARS)
        now=START+5*STEP
        df.attrs["requested"]=now.timestamp()
        f._hist_cache["5minute"]=(now.timestamp(),{"A":df},5)
        result=sv.snapshot(f,["A"],now,trading)
        self.assertEqual(result["rows"][0]["flips"][0]["side"],"Bear")
        self.assertIsNone(result["rows"][0]["bars"][1][-1])
        import json
        json.dumps(result,allow_nan=False)

    def test_shared_closed_cap(self):
        f=self.feed()
        f._hist_warmed=False
        f._HIST_STALE_OK={"5minute":1200}
        now=START+dt.timedelta(hours=12)
        self.env["time"]=NS(time=lambda:now.timestamp(),sleep=lambda _:None)
        self.env["threading"]=threading
        self.env["is_market_open"]=lambda *args:False
        done=threading.Event()
        def limited(tok,interval,days):
            self.calls.append((tok,interval))
            if interval=="5minute":
                raise ValueError("failed")
            return Frame(PRIOR)
        self.provider.candles_for_token=limited
        original=f.constituent_history
        def warm(interval,days):
            try:
                return original(interval,days)
            finally:
                if interval=="5minute":
                    done.set()
        f.constituent_history=warm
        with patch.object(sv,"history_session",return_value=(START,False)):
            f.warm_history()
            self.assertTrue(done.wait(2))
            f.stock_refresh.retry=0
            sv.snapshot(f,["A"],now,trading)
            wait_done(f)
            for _ in range(20):
                f.stock_refresh.retry=0
                f.warm_history()
                original("5minute",5,background=True)
                status=sv.snapshot(f,["A"],now,trading)
                wait_done(f)
            self.assertIn("exhausted",status["paused"])
            self.assertEqual(f.stock_refresh.closed_attempts,2)
            self.assertEqual(sum(interval=="5minute" for _,interval in self.calls),4)
            self.assertEqual(sum(interval=="day" for _,interval in self.calls),2)

    def test_unverified_and_special(self):
        for reason in ("NSE calendar unavailable for 2027","Special session unsupported"):
            f=self.feed()
            self.calls.clear()
            now=START+12*STEP
            self.env["time"]=NS(time=lambda:now.timestamp(),sleep=lambda _:None)
            self.env["threading"]=threading
            f._hist_warmed=False
            done=threading.Event()
            original=f.constituent_history
            def warm(interval,days):
                try:
                    return original(interval,days)
                finally:
                    if interval=="5minute":
                        done.set()
            f.constituent_history=warm
            with patch.object(sv,"sessions",side_effect=ValueError(reason)), patch.object(
                    sv,"history_session",side_effect=lambda t=None:real_session(t or now)):
                self.assertIn(reason,sv.snapshot(f,["A"],now)["note"])
                self.assertIn(reason,sv.momentum_status(f,{},now))
                f.warm_history()
                self.assertTrue(done.wait(2))
                hist=original("5minute",5,background=True)
                self.assertEqual(len(hist),2)
                self.assertEqual(f.stock_refresh.closed_attempts,1)
                self.assertIn("raw history",sv.momentum_status(f,hist,now))
                self.assertIn("stale",sv.momentum_status(f,hist,now+STEP))
            now=START+dt.timedelta(days=4)
            with patch.object(sv,"history_session",return_value=(now,True)):
                original("5minute",5,background=True)
                wait_done(f)
                self.assertEqual(len(self.calls),6)
                self.assertEqual(f._hist_cache["5minute"][0],now.timestamp())

    def test_closed_cap(self):
        for partial in [False,True]:
            f=self.feed()
            self.calls.clear()
            def limited(tok,interval,days):
                self.calls.append(tok)
                if partial and tok==1:
                    return Frame(PRIOR+BARS)
                raise ValueError("missing")
            self.provider.candles_for_token=limited
            for i in range(8):
                now=START+dt.timedelta(hours=9,minutes=15*i)
                f.stock_refresh.retry=0
                with patch.object(time,"time",return_value=now.timestamp()):
                    d=sv.snapshot(f,["A","B"],now,trading)
                    wait_done(f)
            self.assertIn("exhausted",d["paused"])
            self.assertEqual(len(self.calls),4)
            self.assertEqual("bars" in d["rows"][0],partial)
            f.stock_refresh.retry=0
            sv.snapshot(f,["A"],now+dt.timedelta(days=4),trading)
            wait_done(f)
            self.assertEqual(len(self.calls),6)

    def test_closed_and_stale(self):
        f=self.feed()
        now=START+dt.timedelta(hours=12)
        with patch.object(time,'time',return_value=now.timestamp()):
            sv.snapshot(f,['A'],now,trading)
            wait_done(f)
            for i in range(6):
                data=sv.snapshot(f,['A','C'],now+i*STEP,trading)
                self.assertTrue(data['rows'][0]['stale'])
                self.assertEqual(data['rows'][1]['note'],'No history')
            self.assertEqual(len(self.calls),2)


if __name__=='__main__':
    unittest.main()
