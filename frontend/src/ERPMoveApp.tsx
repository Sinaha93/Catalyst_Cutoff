import {useEffect,useState} from 'react';
import {api,setToken,type Session} from './api';
import {ERPCorrections} from './ERPCorrections';

function currentMonth(){
  const today=new Date();
  return `${today.getFullYear()}-${String(today.getMonth()+1).padStart(2,'0')}`;
}

export function ERPMoveApp(){
  const [month,setMonth]=useState(currentMonth);
  const [busy,setBusy]=useState(false);
  const [ready,setReady]=useState(false);
  const [stopped,setStopped]=useState(false);
  const [error,setError]=useState('');

  useEffect(()=>{
    api<Session>('/session').then(session=>{
      if(session.stage!=='ERP 마감처 이동') throw new Error('ERP 마감처 이동 실행 아이콘으로 열어 주세요.');
      setToken(session.token);
      setReady(true);
    }).catch((e:Error)=>setError(e.message));
  },[]);

  async function shutdown(){
    try {
      setBusy(true);
      await api('/shutdown','POST');
      setStopped(true);
    } catch(e) {setError((e as Error).message)}
    finally {setBusy(false)}
  }

  return <>
    <header><div className="brand"><div>ERP 마감처 이동</div></div>
      <div className="header-right"><span className="local"><i/>내 PC에 저장</span>
        <button type="button" disabled={!ready||busy||stopped} onClick={()=>void shutdown()}>프로그램 종료</button>
      </div>
    </header>
    <main>
      {error&&<p role="alert">{error}</p>}
      {stopped?<p role="status">프로그램을 종료했습니다. 이 탭을 닫으셔도 됩니다.</p>:
        ready?<><section className="paper erp-move-month">
          <label>마감월 <input aria-label="마감월" type="month" value={month} min="2000-01" max="2099-12"
            disabled={busy} onChange={e=>{if(e.target.validity.valid&&e.target.value)setMonth(e.target.value)}}/></label>
          <p>마감자료 대조 → 이동 경로 선택 → 로트 검토 → ERP 반영·검산</p>
        </section>
        <ERPCorrections key={month} moveList draft={{month,revision:0,finalized:true}} visible
          onBusy={setBusy} onOpenClosing={()=>{}}/>
        </>:!error&&<p role="status">이동 프로그램을 열고 있습니다.</p>}
    </main>
  </>;
}
