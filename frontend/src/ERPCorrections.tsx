import {useEffect, useRef, useState} from 'react';
import {api, upload, ApiError, type Draft} from './api';
import {ERPInputs,Recovery} from './ERPMaterials'

type Counts = Record<string, number>;
type Row = {part:string; erp:Counts; target:Counts; status:string; source?:string; destination?:string; quantity?:number; message?:string;selection_id?:string;can_reset_retained?:boolean;
  separate?:{origin:string;extra_site:string;extra:number;new_carry:number;destination:string;quantity:number};suggested_retention?:Counts;
  note?:string;origin_row?:number;supplier?:string;retained?:Counts;extra?:number;checked?:string;release?:Counts;carry?:number;remaining?:number;suggestion?:{source:string;destination:string;quantity:number}[];sources?:Counts; destinations?:Counts; final_target?:Counts; manual_route?:boolean};
export type Comparison = {source_id?:string;inputs?:Record<string,string>;notes?:string[];legacy?:boolean;rows:Row[]; ready:boolean; message?:string; configured?:boolean; filename?:string};
type Lot = {receipt:string; line:string; lot:string; lot_date:string; production_date:string; returnable:string};
type Candidate = Omit<Lot,'returnable'> & {received:number; returnable?:number};
type Form = {source_name:string; destination_name:string; source_code:string; destination_code:string; operator:string; lots:Lot[]};
type Job = {receipt:string; lot:string; lot_date:string; quantity:number; production_date:string};
type Plan = {status:string; fingerprint:string; jobs:Job[]; shortage?:number};
export type Result = {status:string; message?:string; stage?:string; lot?:string; marker?:string; actual?:Counts; documents:{lot:string; original:string; stage:string; number:string}[]};

export type Work = {id:string; part:string; status:string; result:Result|null};
const newLot = ():Lot => ({receipt:'',line:'1',lot:'',lot_date:'',production_date:'',returnable:''});
const asan = '현대자동차(주)아산';
const stageNames: Record<string,string> = {verify:'수량 재조회',order:'발주',delivery:'납품',receipt:'입고',return:'반품',preflight:'반품 가능 수량 확인'};
const statuses: Record<string,string> = {transfer:'마감처 변경',carryover:'이월·미마감 확인',mapping_required:'마감처 배분 확인',
  quantity_difference:'수량 차이',review:'ERP 수량 확인',complete:'정정 완료',needs_check:'저장 결과 확인 필요',
  stale:'최신 ERP 수량이 달라졌습니다',rejected:'ERP에서 저장을 거절했습니다',blocked:'입력을 확인해 주세요',
  totals_mismatch:'처리 후 ERP 수량이 마감자료와 다릅니다'};
const quantities = (value:Counts) => Object.entries(value).filter(([,q])=>q!==0).map(([name,q])=>name+' '+q.toLocaleString()+'개').join(' / ') || '0개';
const equalCounts=(a:Counts,b:Counts)=>[...Object.keys(a),...Object.keys(b)].every(k=>(a[k]??0)===(b[k]??0))
const receiptAwaitingReturn = (result:Result) => result.documents.find(doc=>doc.stage==='receipt'&&
  !result.documents.some(other=>other.stage==='return'&&other.original===doc.original&&other.lot===doc.lot));
const resultLabel = (result:Result) => receiptAwaitingReturn(result) ? '입고 저장됨 · 반품 확인 필요'
  : result.stage==='preflight' ? '반품 가능 수량 확인 필요' : statuses[result.status]??result.status;

export function ERPCorrections({draft, visible, onBusy, onOpenClosing, moveList=false}: {
  draft:Pick<Draft,'month'|'revision'|'finalized'>; visible:boolean; onBusy:(busy:boolean)=>void; onOpenClosing:()=>void; moveList?:boolean;
}) {
  const base = '/months/'+draft.month+'/erp-corrections';
  const [configured, setConfigured] = useState(false);
  const [erpAddress, setErpAddress] = useState('');
  const [comparison, setComparison] = useState<Comparison>();
  const [workHistory, setWorkHistory] = useState<Work[]>([]);
  const [candidates, setCandidates] = useState<Candidate[]>();
  const [selected, setSelected] = useState<Row>();
  const [form, setForm] = useState<Form>();
  const [plan, setPlan] = useState<Plan>();
  const [result, setResult] = useState<Result>();
  const [resultPart, setResultPart] = useState<string>();
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [query, setQuery] = useState('');
  const [view, setView] = useState<'transfer'|'attention'|'all'|'complete'|'progress'|'excluded'>('transfer');
  const [activity, setActivity] = useState('');
  const [failedLoad, setFailedLoad] = useState(false);
  const [reload, setReload] = useState(0);
  const fileInput = useRef<HTMLInputElement>(null);
  const searchInput = useRef<HTMLInputElement>(null);
  const connectionDetails = useRef<HTMLDetailsElement>(null);
  const addressInput = useRef<HTMLInputElement>(null);
  const reviewForm = useRef<HTMLFormElement>(null);
  const detailTitle = useRef<HTMLHeadingElement>(null);
  const historySection = useRef<HTMLElement>(null);
  const resultTitle = useRef<HTMLHeadingElement>(null);

  type BatchItem={row:Row,form:Form,plan:Plan}
  const [invalid,invalidate]=useState(false)
  const [operator,remember]=useState('')
  const [picked,pick]=useState<string[]>([])
  const [batch,stageBatch]=useState<BatchItem[]>([])
  const [batchNote,statusBatch]=useState('')
  const [autoNote,setAutoNote]=useState('')
  const [remote,setRemote]=useState('')
  const [versionOK,version]=useState(false)
  const [recheck,setRecheck]=useState(false)
  const [historyOpen,openHistory]=useState(false)
  const stopAfter=useRef(false)
  const hasBatch=batch.length>0
  const locked=busy||!!remote
  const clearSelection=()=>{setSelected(undefined);setForm(undefined);setPlan(undefined);setResult(undefined);setCandidates(undefined);setAutoNote('')}
  const clearQueue=()=>{pick([]);stageBatch([]);statusBatch('')}
  function suspend(){clearSelection();clearQueue();invalidate(true)}
  function apply(data:Comparison){
    clearSelection();clearQueue();invalidate(false);setComparison(data);setQuery('')
    setView(data.rows.some(r=>r.status==='transfer')?'transfer':data.rows.some(r=>!['complete','excluded'].includes(r.status))?'attention':'all')
  }
  function fail(e:unknown){
    setError(e instanceof ApiError&&e.code==='OFFLINE'?'응답 대기가 끝났습니다. 저장을 반복하지 말고 ERP 상태를 확인해 주세요.':(e as Error).message)
    setPlan(undefined);stageBatch([])
    if(e instanceof ApiError&&e.code==='ERP_PLAN_CHANGED'){
      clearSelection();pick([]);setReload(n=>n+1)
    }
    if(e instanceof ApiError&&['OFFLINE','INVALID_RESPONSE','UPLOAD_CONNECTION','ERP_BUSY'].includes(e.code)){
      setRecheck(true);openHistory(true)
    }
  }
  async function run(label:string,fn:()=>Promise<void>){
    if(locked)return
    setError('');setBusy(true);onBusy(true);setActivity(label)
    try{await fn()}catch(e){fail(e)}
    finally{setBusy(false);onBusy(false)}
  }
  useEffect(()=>{
    if(!visible)return
    let active=true,timer:number,observed=false
    async function poll(){
      try{
        const r=await api<{stage?:string;part?:string;lot?:string;index?:number;total?:number;last?:string;waiting?:number}>('/erp-corrections/progress')
        if(!active)return
        version(true)
        const text=r.stage?[r.part,r.index?r.index+'/'+r.total+' 로트':'',r.lot,stageNames[r.stage]??'자료 확인',r.last?'마지막 전표 '+r.last:'',r.waiting?'미반품 '+r.waiting+'개':''].filter(Boolean).join(' · '):''
        setRemote(text)
        if(text)observed=true
        if(!busy){
          onBusy(!!text)
          if(!text&&(observed||recheck)){
            const [data,work]=await Promise.all([api<Comparison>(base),api<Work[]>(base+'/history')])
            if(!active)return
            setComparison(data);setWorkHistory(work);clearSelection();clearQueue();setRecheck(false);observed=false
          }
        }
      }catch{if(active)version(false);if(active&&recheck)setError('실행 상태를 아직 확인하지 못했습니다. ERP 작업을 다시 시작하지 마세요.')}
      if(active)timer=window.setTimeout(poll,busy||observed||recheck?900:5000)
    }
    void poll()
    return ()=>{active=false;window.clearTimeout(timer)}
  },[base,busy,visible,recheck])
  type Recommendation={source_code:string;destination_code:string;lots:(Omit<Lot,'returnable'>&{returnable:number;price:number;warehouse:string})[];shortage:number;omitted:string[];stock:boolean;price?:number}
  const recommend=async(row:Row)=>{
    const rec=await api<Recommendation>(base+'/'+row.part+'/recommend?source_id='+comparison?.source_id,'POST',{},300000)
    const lots=rec.lots.map(({warehouse,price,returnable,...l})=>({...l,returnable:String(returnable)}))
    const form:Form={source_name:row.source!,destination_name:row.destination!,source_code:rec.source_code,destination_code:rec.destination_code,operator,lots:lots.length?lots:[newLot()]}
    return {rec,form}
  }
  function bodyOf(row:Row,f:Form){
    if(moveList&&!row.selection_id)throw new Error('이동 목록을 다시 불러온 후 품번을 선택해 주세요.')
    return {...f,selection_id:row.selection_id,lots:f.lots.map(l=>({...l,returnable:Number(l.returnable)}))}
  }
  async function preview(row:Row,f:Form){
    const next=await api<Plan>(base+'/'+encodeURIComponent(row.part)+'/preview','POST',bodyOf(row,f))
    if(next.status==='review'&&next.jobs.reduce((sum,job)=>sum+job.quantity,0)!==row.quantity)
      throw new Error(row.part+' · 선택한 수량과 검토 수량이 다릅니다. 목록을 다시 불러온 후 검토해 주세요.')
    return next
  }
  async function resetRetained(row:Row){
    if(!row.can_reset_retained||!comparison?.source_id)return
    await run('기존 잔량 배정을 해제합니다.',async()=>{
      const data=await api<Comparison>(base+'/'+encodeURIComponent(row.part)+'/reset-retained','POST',{source_id:comparison.source_id})
      apply(data)
      const next=data.rows.find(r=>r.part===row.part)
      if(next){setView('all');select(next)}
    })
  }
  async function saveRetained(fields?:FormData){
    if(!selected||(!selected.retained&&!selected.separate))return
    const split=selected.separate
    const allocation=split?{[split.origin]:split.new_carry,[split.extra_site]:split.extra}:
      Object.fromEntries(Object.keys(selected.retained??{}).map(k=>[k,Number(fields?.get(k))]))
    await run('이번 달에 남길 수량을 대조합니다.',async()=>{
      const data=await api<Comparison>(base+'/'+selected.part+'/retain','POST',{source_id:comparison?.source_id,allocation,confirm_extra:!!split})
      apply(data)
      const row=data.rows.find(r=>r.part===selected.part)
      if(row){setView('all');select(row)}
    })
  }
  async function autoFill(){
    if(!selected)return
    setPlan(undefined);setCandidates(undefined);setAutoNote('')
    await run('반품 가능량과 원납품 생산일자를 확인하고 있습니다.',async()=>{
      const {rec,form:filled}=await recommend(selected)
      filled.destination_code ||= form?.destination_code??''
      setForm(filled)
      setAutoNote([rec.stock?'LOT 수불 반영':'ERP 반품 가능 수량 기준',rec.price?'등록 단가 '+rec.price.toLocaleString()+'원':'',...rec.lots.map(x=>x.lot+' '+x.warehouse+' · 원입고 '+x.price.toLocaleString()+'원'),...rec.omitted.slice(0,3),rec.shortage?'부족 '+rec.shortage+'개':'',!filled.destination_code?'새 거래처 번호를 확인해 주세요.':''].filter(Boolean).join(' / '))
      if(!rec.shortage&&filled.destination_code&&filled.operator)setPlan(await preview(selected,filled))
    })
  }
  async function prepareBatch(){
    clearSelection();stageBatch([]);statusBatch('');stopAfter.current=false
    await run('선택 품번의 로트를 검토하고 있습니다.',async()=>{
      const prepared:BatchItem[]=[]
      for(const part of picked){
        if(stopAfter.current)return
        const row=visibleRows.find(x=>x.part===part&&x.status==='transfer')
        if(!row||unfinished.some(w=>w.part===part))throw new Error(part+' · 진행 중인 작업이나 목록을 확인해 주세요.')
        setActivity(part+' · '+(prepared.length+1)+' / '+picked.length+' 로트 검토')
        const {rec,form}=await recommend(row)
        if(rec.shortage||!form.destination_code)throw new Error(part+' · '+(rec.shortage?'반품 가능량 '+rec.shortage+'개 부족. '+(rec.omitted[0]??''):'거래처 번호를 확인할 수 없습니다.')+' 해당 품번을 개별 검토하세요.')
        const plan=await preview(row,form)
        if(plan.status!=='review')throw new Error(part+' · 이동 수량을 확인하세요.')
        prepared.push({row,form,plan})
      }
      if(!stopAfter.current)stageBatch(prepared)
    })
  }
  async function executeBatch(){
    if(invalid||!batch.length||batch.some(x=>!visibleRows.includes(x.row)))return
    const jobs=batch.slice()
    stageBatch([]);stopAfter.current=false
    await run('선택한 경로를 순서대로 처리합니다.',async()=>{
      let done=0,interrupted=''
      try{
        for(const {row,form,plan} of jobs){
          if(stopAfter.current)break
          setActivity(row.part+' · '+(done+1)+' / '+jobs.length+' 처리')
          interrupted=row.part
          setResult(undefined)
          const resp=await api<Result>(base+'/'+row.part+'/execute','POST',{reviewed:bodyOf(row,form),fingerprint:plan.fingerprint},300000)
          setResultPart(row.part);setResult(resp)
          if(resp.status!=='complete'){openHistory(true);break}
          done++;interrupted=''
        }
      } finally {
        const summary='선택한 경로 '+jobs.length+'건 중 '+done+'건 완료'
        statusBatch(done===jobs.length?summary+' · 품번별 남은 경로는 목록에서 확인하세요.':
          '연속 처리 중단 · '+summary+' · 미완료 '+(jobs.length-done)+'건'+(interrupted?' · '+interrupted+' 확인 필요':''))
        pick([]);await refreshHistory();setComparison(await api<Comparison>(base))
      }
    })
  }
  const refreshSelected=async()=>{
    if(!selected)return
    setPlan(undefined);clearQueue()
    await run('현재 ERP 수량을 다시 조회합니다.',async()=>{
      const data=await api<Comparison>(base+'/'+selected.part+'/refresh','POST',{},160000)
      const row=data.rows.find(r=>r.part===selected.part)
      apply(data)
      if(row&&row.status==='transfer')select(row)
      else if(row){setView('all');setQuery(row.part)}
    })
  }
  const filterChanged=()=>{clearSelection();clearQueue();setError('')}

  useEffect(()=>{
    if(!visible) return;
    let active=true;
    setLoading(true);setFailedLoad(false);
    Promise.all([api<Comparison>(base),api<Work[]>(base+'/history'),api<{configured:boolean}>('/erp-corrections/connection')]).then(([data,history,connection])=>{if(active){setComparison(data);setWorkHistory(history);setConfigured(connection.configured)}})
      .catch((e:Error)=>{if(active){setError(e.message);setFailedLoad(true)}})
      .finally(()=>{if(active)setLoading(false)});
    return ()=>{active=false};
  },[base, draft.revision, visible, reload]);
  useEffect(()=>{
    if(!selected)return
    detailTitle.current?.focus({preventScroll:true})
    const queue=document.querySelector<HTMLElement>('.erp-queue-list')
    const active=queue?.querySelector<HTMLElement>('.erp-queue-row.selected')
    if(queue&&active){
      const rect=active.getBoundingClientRect(),parent=queue.getBoundingClientRect()
      if(rect.top<parent.top||rect.bottom>parent.bottom)queue.scrollTop+=rect.top-parent.top-6
    }
  },[selected]);
  useEffect(()=>{if(result) resultTitle.current?.focus()},[result]);

  function select(row:Row){
    if(selected===row) return;
    setAutoNote('');clearQueue()
    setSelected(row);setPlan(undefined);setResult(undefined);setCandidates(undefined);setError('');
    if(row.status!=='transfer'){setForm(undefined);return}
    const destination = row.destination === '현대 아산' ? asan : row.destination ?? '';
    setForm({source_name:row.source ?? '',destination_name:destination,source_code:'',destination_code:'',operator,lots:[newLot()]});
  }
  function update(field:keyof Omit<Form,'lots'>, value:string){
    if(field==='operator')remember(value)
    if(form){setForm({...form,[field]:value});setPlan(undefined);setError('')}
  }
  function updateLot(index:number, field:keyof Lot, value:string){
    if(form){setForm({...form,lots:form.lots.map((item,i)=>i===index?{...item,[field]:value}:item)});setPlan(undefined);setError('')}
  }
  async function submit(execute:boolean){
    if(!selected||!form||locked||invalid||recheck||!visibleRows.includes(selected)||(execute&&!canExecute)) return;
    if(!form.operator.trim()){setError('목록 위에 반품 담당자를 입력해 주세요.');return}
    const path = base+'/'+encodeURIComponent(selected.part);
    if(execute&&(!configured||plan?.status!=='review'||(result?.status==='complete'&&resultPart===selected.part))) return;
    setActivity(execute?'ERP에 반영하고 있습니다. 전용 Chrome 창에 로그인 화면이 열리면 로그인해 주세요.':'로트별 수량을 계산하고 있습니다.');
    setBusy(true);onBusy(true);setError('');
    try {
      if(execute){
        const response=await api<Result>(path+'/execute','POST',{reviewed:bodyOf(selected,form),fingerprint:plan?.fingerprint},300000);
        if(moveList&&response.status==='complete'){
          setSelected(undefined);setForm(undefined);setPlan(undefined);setCandidates(undefined);
          setComparison(await api<Comparison>(base));
        }
        if(response.status!=='complete'){setPlan(undefined);openHistory(true)}
        setResultPart(selected.part);setResult(response);
      } else {
        setResult(undefined);
        setPlan(await preview(selected,form));
      }
    } catch(e) {fail(e)}
    finally {
      if(execute) await refreshHistory();
      setBusy(false);onBusy(false);
    }
  }

  async function registerLatest(file:File){
    suspend();setActivity(moveList?'마감처 이동 목록을 읽고 있습니다.':'입고 현황 엑셀을 읽고 있습니다.');
    setBusy(true);onBusy(true);setError('');
    try {
      apply(await upload<Comparison>(base+'/latest?filename='+encodeURIComponent(file.name),file));
      setSelected(undefined);setForm(undefined);setPlan(undefined);setResult(undefined);setCandidates(undefined);setQuery('');setView('transfer');
    } catch(e) {fail(e)}
    finally {setBusy(false);onBusy(false)}
  }

  async function routeTransfer(fields?:FormData){
    if(!selected||busy) return;
    setActivity('이동 경로와 수량을 확인하고 있습니다.');setBusy(true);onBusy(true);setError('');
    try {
      const response=await api<Comparison>(base+'/'+encodeURIComponent(selected.part)+'/route',fields?'POST':'DELETE',fields?{
        source:fields.get('source'),destination:fields.get('destination'),quantity:Number(fields.get('quantity')),
      }:undefined);
      setComparison(response);
      const row=response.rows.find(row=>row.part===selected.part);
      if(row){setView('all');select(row)}
    } catch(e) {fail(e)}
    finally {setBusy(false);onBusy(false)}
  }
  async function findLots(){
    if(!selected||!form||busy) return;
    setPlan(undefined);setCandidates(undefined);setActivity('ERP에서 원입고 로트를 조회하고 있습니다. 전용 Chrome 창에 로그인 화면이 열리면 로그인해 주세요.');
    setBusy(true);onBusy(true);setError('');
    try {
      const data=await api<{lots:Candidate[];source_code:string}>(
        base+'/'+encodeURIComponent(selected.part)+'/source-lots','POST',{},150000);
      setCandidates(data.lots);
      if(data.source_code) setForm({...form,source_code:data.source_code});
      setPlan(undefined);
    } catch(e) {fail(e)}
    finally {setBusy(false);onBusy(false)}
  }
  async function chooseLot(candidate:Candidate){
    if(!selected||!form||busy||!form.source_code||
      form.lots.some(lot=>lot.receipt===candidate.receipt&&lot.lot===candidate.lot)) return;
    const {received: _received, returnable: _returnable, production_date: _productionDate, ...identity}=candidate;
    const lots=form.lots.length===1&&!form.lots[0].receipt?[]:form.lots;
    if(lots.length>=30) return;
    setActivity('ERP에서 이 원입고의 반품 가능 수량과 생산일자를 확인하고 있습니다.');
    setBusy(true);onBusy(true);setError('');
    setPlan(undefined);
    try {
      const checked=await api<{returnable:number;production_date:string}>(
        base+'/'+encodeURIComponent(selected.part)+'/check-lot','POST',{...identity,source_code:form.source_code},150000);
      setCandidates(items=>items?.map(item=>item.receipt===candidate.receipt&&item.line===candidate.line?
        {...item,returnable:checked.returnable}:item));
      if(checked.returnable>0){
        setForm({...form,lots:[...lots,{...identity,production_date:checked.production_date,returnable:String(checked.returnable)}]});
      }
    } catch(e) {fail(e)}
    finally {setBusy(false);onBusy(false)}
  }

  async function saveConnection(e:React.FormEvent){
    e.preventDefault();
    setError('');
    clearSelection();clearQueue();setActivity('ERP 주소를 저장하고 있습니다.');
    setBusy(true);
    onBusy(true);
    try {
      const response=await api<{configured:boolean}>('/erp-corrections/connection','POST',{url:erpAddress});
      setConfigured(response.configured);
      setErpAddress('');
    } catch(e) {fail(e)}
    finally {setBusy(false);onBusy(false)}
  }

  async function refreshHistory(){
    try {setWorkHistory(await api<Work[]>(base+'/history'))}
    catch(e) {fail(e)}
  }
  async function resume(work:Work){
    if(busy) return;
    setActivity('저장된 전표를 확인하고 남은 단계를 처리하고 있습니다.');
    setBusy(true);onBusy(true);setError('');
    try {
      clearSelection();clearQueue()
      const response=await api<Result>(base+'/history/'+work.id+'/resume','POST',{},300000);
      if(moveList&&response.status==='complete'){
        setSelected(undefined);setForm(undefined);setPlan(undefined);setCandidates(undefined);
        setComparison(await api<Comparison>(base));
      }
      setResultPart(work.part);setResult(response);
    } catch(e) {fail(e)}
    finally {await refreshHistory();setBusy(false);onBusy(false)}
  }

  const rows = comparison?.rows ?? [];
  const unfinished = workHistory.filter(work=>work.status!=='complete'&&work.status!=='stale');
  const transferCount = rows.filter(row=>row.status==='transfer'&&!unfinished.some(w=>w.part===row.part)).length;
  const needsAttention=(row:Row)=>!['transfer','complete','excluded'].includes(row.status)
  const attentionCount = rows.filter(needsAttention).length;
  const excludedCount=rows.filter(row=>row.status==='excluded').length
  const search = query.trim().toLowerCase();
  const visibleRows = rows.filter(row=>{
    const pending=unfinished.some(w=>w.part===row.part)
    const matchesView = view==='all'||(view==='progress'?pending:!pending&&(view==='attention'?needsAttention(row):row.status===view));
    return matchesView&&[row.part, ...Object.keys(row.erp), ...Object.keys(row.target)]
      .some(value=>value.toLowerCase().includes(search));
  });
  const selectedWork = unfinished.find(work=>work.part===selected?.part);
  const ready = plan?.status==='review';
  const partial = moveList&&result?.status==='complete'&&rows.some(r=>r.part===resultPart&&r.status!=='complete')
  const completed = result?.status==='complete'&&(!selected||resultPart===selected.part)&&!partial;
  const canExecute = Boolean(draft.finalized&&comparison?.ready&&configured&&selected&&visibleRows.includes(selected)&&ready&&versionOK&&!locked&&!recheck&&!invalid&&!loading&&!completed&&!selectedWork&&!hasBatch&&!picked.length);
  const openConnection = ()=>{
    if(connectionDetails.current) connectionDetails.current.open=true;
    addressInput.current?.focus();
  };
  let actionHint = '왼쪽에서 반영할 품번을 선택해 주세요.';
  let nextAction: {label:string; run:()=>void}|undefined;
  if(locked) actionHint = [activity,remote].filter(Boolean).join(' · ');
  else if(!versionOK)actionHint='프로그램 연결을 확인하고 있습니다. 이 상태가 계속되면 프로그램을 종료하고 다시 열어 주세요.'
  else if(recheck)actionHint='처리 상태를 확인하고 있습니다. 다시 저장하지 마세요.'
  else if(invalid)actionHint='자료 교체 중입니다. 파일을 다시 대조하거나 기존 자료를 선택하세요.'
  else if(batchNote)actionHint=batchNote
  else if(partial)actionHint='이번 경로 완료 · 품번에 남은 경로가 있습니다.'
  else if(picked.length)actionHint='선택한 품번의 표시된 경로만 처리합니다. 각 경로를 확인해 주세요.'
  else if(loading) actionHint = 'ERP 비교 자료를 불러오고 있습니다.';
  else if(failedLoad){
    actionHint = '비교 자료를 불러오지 못했습니다.';
    nextAction = {label:'다시 불러오기',run:()=>{setError('');setReload(n=>n+1)}};
  } else if(!draft.finalized){
    actionHint = '먼저 이 달 마감을 확정해 주세요.';
    nextAction = {label:'마감 확정 화면 열기',run:onOpenClosing};
  } else if(completed) actionHint = 'ERP 반영 완료. 처리 결과에서 전표번호와 재조회 수량을 확인할 수 있습니다.';
  else if(selectedWork){
    actionHint = '이 품번에 이어서 처리할 작업이 있습니다. 저장된 전표를 먼저 확인합니다.';
    nextAction = configured?{label:'저장된 작업 보기',run:()=>historySection.current?.focus()}:{label:'ERP 주소 설정',run:openConnection};
  } else if(!comparison?.ready){
    actionHint = moveList?'마감자료로 이동 목록을 만들거나 기존 이동 목록을 선택하세요.':'비교할 최신 ERP 입고 현황 엑셀을 등록해 주세요.';
    if(!moveList)nextAction = {label:'ERP 입고 엑셀 선택',run:()=>fileInput.current?.click()};
  } else if(selected?.separate)actionHint='추가 입고를 별도로 남길지 확인하세요. 이 단계에서는 전표를 저장하지 않습니다.'
  else if(selected?.retained)actionHint='남길 수량을 확인하거나 수정하세요. 적용하면 이동할 수량이 표시됩니다.'
  else if(selected?.can_reset_retained&&selected.status==='complete')actionHint='배정 후 이동할 수량이 없습니다. 잔량을 바꾸려면 잔량 다시 배정을 누르세요.'
  else if(selected?.status==='mapping_required'){
    actionHint = '출발 마감처와 도착 마감처를 선택하고 이번 이동 수량을 입력해 주세요.';
  } else if(transferCount===0&&unfinished.length){
    actionHint = '진행 중인 전표를 먼저 확인해 주세요.';
    nextAction = {label:'진행 중 보기',run:()=>{filterChanged();setView('progress');openHistory(true)}};
  } else if(transferCount===0){
    actionHint = attentionCount?'바로 반영할 품목이 없습니다. 확인 필요 품목의 차이 사유를 확인해 주세요.':'ERP에 반영할 수량 차이가 없습니다.';
    if(attentionCount) nextAction = {label:'확인 필요 품목 보기',run:()=>{setView('attention');searchInput.current?.focus()}};
  } else if(!selected){
    nextAction = {label:'품번 찾기',run:()=>{setView('transfer');searchInput.current?.focus()}};
  } else if(!configured){
    actionHint = 'ERP 주소를 저장하면 원입고를 조회하고 전표를 반영할 수 있습니다.';
    nextAction = {label:'ERP 주소 설정',run:openConnection};
  } else if(moveList&&!ready&&form&&!form.lots[0]?.receipt){
    actionHint='로트와 거래처 번호를 자동으로 찾습니다. 수량을 검토한 뒤에만 ERP에 반영합니다.'
    nextAction={label:'자동으로 로트 찾기',run:()=>void autoFill()}
  } else if(!ready){
    actionHint = plan?.status==='blocked'
      ? `로트 수량이 ${plan.shortage?.toLocaleString()}개 부족합니다. 로트를 추가하거나 사용 가능 수량을 확인해 주세요.`
      : '오른쪽에서 원입고 로트와 수량을 입력하고 로트 배분을 확인해 주세요.';
    nextAction = {label:'로트 배분 확인',run:()=>reviewForm.current?.requestSubmit()};
  } else actionHint = '새 마감처 입고를 저장한 뒤 기존 마감처 반품을 저장합니다.';

  const disabled=locked||recheck||!versionOK
  return <section className="paper erp-corrections" aria-label="ERP 마감처 정정">
    <div className="erp-actionbar" aria-busy={locked}>
      <div className="erp-action-context">
        <h2>{selected?.source?`${selected.part} · ${selected.source} → ${selected.destination} · ${selected.quantity?.toLocaleString()}개`:selected?.part??(moveList?'이동 목록 검토':'ERP 마감처 정정')}</h2>
        <p id="erp-action-state" role="status">{actionHint}</p>
        {error&&!busy&&<p className="erp-action-error" role="alert">{error}</p>}
      </div>
      <div className="erp-action-buttons">
        {invalid&&!disabled&&<button type="button" onClick={()=>{setError('');invalidate(false);setReload(n=>n+1)}}>기존 자료 다시 선택</button>}
        {nextAction&&!disabled&&<button type="button" className="primary" onClick={nextAction.run}>{nextAction.label}</button>}
        <button className={canExecute?'primary':'erp-execute'} type="button" aria-describedby="erp-action-state" disabled={!canExecute}
          onClick={()=>void submit(true)}>ERP 반영 실행{canExecute&&selected?' · '+selected.part+' '+selected.source+' → '+selected.destination+' '+selected.quantity?.toLocaleString()+'개':''}</button>
      </div>
    </div>
    <div className="editor-body erp-body">

      {moveList&&<ERPInputs key={(comparison?.source_id??draft.month)+'-'+reload} base={base} month={draft.month} busy={disabled||loading} run={run} data={comparison} reset={suspend} commit={apply}/>}
      <div className="erp-setup">
        {draft.finalized&&<label className="erp-latest">
          <span>{moveList?(comparison?.ready?'사용 중인 자료':'기존 이동 목록 열기'):'최신 ERP 입고 현황'} <small>{comparison?.filename??'엑셀 파일 필요'}</small></span>
          {moveList&&comparison?.ready&&<span>다른 이동 목록 열기</span>}
          <input ref={fileInput} aria-label={moveList?'ERP 마감처 이동 목록 엑셀':'최신 ERP 입고 현황 엑셀'} type="file" accept=".xlsx" disabled={busy} onChange={e=>{
            const file=e.currentTarget.files?.[0];
            e.currentTarget.value='';
            if(file) void registerLatest(file);
          }}/>
        </label>}
        {draft.finalized&&<details ref={connectionDetails} className="erp-connection"><summary>ERP 주소 <span>{configured?'저장됨':'설정 필요'}</span></summary>
          <form className="erp-actions" onSubmit={saveConnection}>
            <label>ERP 접속 주소<input ref={addressInput} type="url" value={erpAddress} required disabled={busy} onChange={e=>setErpAddress(e.target.value)}/></label>
            <button type="submit" disabled={busy}>주소 저장</button>
          </form>
        </details>}
      </div>
      {moveList&&comparison?.ready&&<div className="move-batch">
        <label>반품 담당자 <input disabled={disabled} value={operator} placeholder="이번 작업에 사용" onChange={e=>{remember(e.target.value);update('operator',e.target.value);stageBatch([])}}/></label>
        <button type="button" disabled={disabled||invalid||!configured||!visibleRows.some(r=>r.status==='transfer')} onClick={()=>{
          clearSelection();clearQueue();pick(picked.length?[]:visibleRows.filter(r=>r.status==='transfer'&&!unfinished.some(w=>w.part===r.part)).map(r=>r.part))
        }}>{picked.length?'선택 해제':'표시된 이동 경로 선택'}</button>
        {!!picked.length&&<><button disabled={disabled||invalid||!operator.trim()} onClick={()=>void prepareBatch()}>선택 {picked.length}건 로트 자동 검토</button>
          {busy&&<button type="button" onClick={()=>{stopAfter.current=true;statusBatch('현재 경로 종료 후 멈춥니다.')}}>현재 경로 후 중단</button>}</>}
        {batchNote&&busy&&<span role="status">{batchNote}</span>}
        {hasBatch&&<div className="move-batch-list">{batch.map(({row,plan})=><p key={row.part}>{row.part} · {row.source} → {row.destination} · {plan.jobs.map(j=>j.lot+' '+j.quantity.toLocaleString()+'개').join(' / ')}</p>)}
        <button className="primary" disabled={disabled||invalid} type="button" onClick={()=>void executeBatch()}>검토한 {batch.length}개 경로 ERP 연속 반영</button></div>}
      </div>}
      <div className="erp-split">
        <section className="erp-queue" aria-label="ERP 품번 목록">
          <div className="erp-queue-head">
            <h2>품번 목록</h2>
            {comparison?.ready&&<>
              <label>품번·마감처 검색<input type="search" ref={searchInput} value={query} disabled={disabled} onChange={e=>{filterChanged();setQuery(e.target.value)}} placeholder="품번 또는 거래처명"/></label>
              <div className="erp-filters" aria-label="품번 구분">
                <button type="button" aria-pressed={view==='transfer'} disabled={disabled} onClick={()=>{filterChanged();setView('transfer')}}>변경 대상 {transferCount}</button>
                <button type="button" aria-pressed={view==='attention'} disabled={disabled} onClick={()=>{filterChanged();setView('attention')}}>확인 필요 {attentionCount}</button>
                {moveList&&excludedCount>0&&<button type="button" aria-pressed={view==='excluded'} disabled={disabled} onClick={()=>{filterChanged();setView('excluded')}}>이동 제외 {excludedCount}</button>}
                {moveList&&<><button type="button" disabled={disabled} aria-pressed={view==='progress'} onClick={()=>{filterChanged();setView('progress');openHistory(true)}}>진행 중 {unfinished.length}</button>
                <button type="button" disabled={disabled} aria-pressed={view==='complete'} onClick={()=>{filterChanged();setView('complete')}}>일치 {rows.filter(r=>r.status==='complete').length}</button></>}
                <button type="button" aria-pressed={view==='all'} disabled={disabled} onClick={()=>{filterChanged();setView('all')}}>전체 {rows.length}</button>
              </div>
            </>}
          </div>
          {comparison?.ready&&<div className="erp-queue-list">
            {visibleRows.length===0?<p className="erp-empty">{search?'검색 조건에 맞는 품목이 없습니다.':view==='transfer'?'변경 대상 품목이 없습니다.':view==='attention'?'확인 필요 품목이 없습니다.':'해당 구분에 표시할 품목이 없습니다.'}</p>
              :visibleRows.map(row=>{
                const tag = workHistory.find(work=>work.part===row.part);
                return <div className={selected?.part===row.part?'erp-queue-row selected':'erp-queue-row'} key={row.part}>
                  {moveList&&row.status==='transfer'&&!unfinished.some(w=>w.part===row.part)&&<input aria-label={row.part+' 연속 처리 선택'} type="checkbox" disabled={disabled||invalid} checked={picked.includes(row.part)} onChange={()=>{clearSelection();clearQueue();pick(picked.includes(row.part)?picked.filter(x=>x!==row.part):[...picked,row.part])}}/>}
                  {row.status==='transfer'||(moveList&&(row.status==='mapping_required'||!!row.retained||!!row.separate||row.can_reset_retained))
                    ?<button type="button" aria-pressed={selected?.part===row.part} disabled={disabled||invalid} onClick={()=>select(row)}>
                      <strong>{row.part}</strong>
                      <span>{row.status==='transfer'?`${row.source} → ${row.destination} · ${row.quantity?.toLocaleString()}개`:row.message??row.note??statuses[row.status]}</span>
                      {!!tag&&(!moveList||tag.status!=='complete')&&<small>{statuses[tag.status]??'실행 대기'}</small>}
                    </button>
                    :<div className="erp-attention"><strong>{row.part}</strong><span>{row.message??statuses[row.status]??row.status}</span>
                      <small>{row.checked?'ERP 확인 '+row.checked:'입고 자료'} {quantities(row.erp)}<br/>당월 목표 {quantities(row.target)}</small></div>}
                </div>;
              })}
          </div>}
          {!comparison?.ready&&<p className="erp-empty">{loading?'비교 자료를 읽고 있습니다.':moveList?'마감자료를 비교하면 품번이 표시됩니다.':draft.finalized?'ERP 입고 현황을 등록하면 품번이 표시됩니다.':'마감 확정 후 ERP와 수량을 비교합니다.'}</p>}
        </section>
        <section className="erp-detail" aria-label="선택 품번 상세">
          {selected?<div className="erp-detail-head">
            <h2 ref={detailTitle} tabIndex={-1}>{selected.part} {selected.supplier&&<small> · {selected.supplier} {selected.origin_row}행</small>}</h2>
            {selected.note&&<p>{selected.note}</p>}
            <dl className="erp-comparison">
              <div><dt>{selected.checked?'ERP 확인 '+selected.checked:'목록 기준 수량'}</dt><dd>{quantities(selected.erp)}</dd></div>
              <div><dt>{moveList&&selected.quantity?'이번 이동 후':'확정 마감'}</dt><dd>{quantities(selected.target)}</dd></div>
              <div><dt>변경 수량</dt><dd>{selected.quantity?`${selected.quantity.toLocaleString()}개`:selected.separate?'추가 입고 확인':selected.retained?'잔량 배정 필요':selected.status==='complete'?'0개':'경로 지정 필요'}</dd></div>
            </dl>
            {selected.final_target&&!equalCounts(selected.final_target,selected.target)&&
              <p>전체 이동 완료 후 목표 · {quantities(selected.final_target)}</p>}
            {moveList&&!selected.retained&&<div className="move-check"><button type="button" disabled={!configured||disabled||invalid||!!selectedWork} onClick={()=>void refreshSelected()}>현재 수량 다시 조회</button>
             {!!selected.remaining&&<span>품번 전체 이동 잔량 {selected.remaining.toLocaleString()}개</span>}
             {!!selected.carry&&<span>이월 {selected.carry.toLocaleString()}개</span>}
             {selected.release&&Object.keys(selected.release).length>0&&<span>전월 정산 제외 {quantities(selected.release)}</span>}</div>}
            {selected.manual_route&&<button type="button" disabled={busy||Boolean(selectedWork)} onClick={()=>void routeTransfer()}>이동 경로 다시 지정</button>}
            {moveList&&selected.can_reset_retained&&<button type="button" disabled={disabled||invalid||!!selectedWork} onClick={()=>void resetRetained(selected)}>잔량 다시 배정</button>}
          </div>:<div className="erp-detail-head erp-empty">
            <h2>선택 품번 상세</h2>
            <p>{comparison?.ready?'품번을 누르면 한 경로를 검토합니다. 여러 경로는 왼쪽 체크박스로 선택하세요.':moveList?'마감자료로 목록을 만들거나 기존 이동 목록을 선택하세요.':'마감 확정 후 ERP와 수량을 비교합니다.'}</p>
            {moveList&&comparison?.ready&&!search&&<div className="erp-comparison">
            <div><dt>이동 경로 확인</dt><dd>{rows.filter(r=>r.status==='mapping_required').length}품번</dd></div>
            <div><dt>이월 잔량 배정</dt><dd>{rows.filter(r=>r.retained).length}품번</dd></div>
            <div><dt>수량·자료 확인</dt><dd>{rows.filter(r=>!r.retained&&['review','quantity_difference'].includes(r.status)).length}품번</dd></div>
            </div>}
          </div>}
          {moveList&&selected?.separate&&<fieldset disabled={disabled||invalid||!!selectedWork}>
            <legend>추가 입고 분리</legend>
            <p>{selected.separate.extra_site} {selected.separate.extra}개는 희성 출하에 없는 물량입니다. 해당 거래처에 남겨 둘 수 있습니다.</p>
            <p>{selected.separate.origin} 신규 이월 {selected.separate.new_carry}개 · {selected.separate.destination} 이동 {selected.separate.quantity}개</p>
            <button type="button" onClick={()=>void saveRetained()}>추가 입고 {selected.separate.extra}개 유지 후 이동량 확인</button>
          </fieldset>}
          {moveList&&selected?.retained&&<form key={selected.part} onSubmit={e=>{e.preventDefault();void saveRetained(new FormData(e.currentTarget))}}>
            <fieldset disabled={disabled||invalid}><legend>기존 거래처에 남길 수량 · 합계 {selected.extra?.toLocaleString()}개</legend>
             <p>이동 건수를 줄이도록 잔량이 작은 마감처부터 채웠습니다. 수정할 수 있으며 빈칸은 0개입니다.</p>
             <div className="erp-field-grid">{Object.entries(selected.retained).map(([k,n])=><label key={k}>{k} · 최대 {n.toLocaleString()}개<input name={k} defaultValue={selected.suggested_retention?.[k]} placeholder="0" type="number" min="0" max={n} step="1"/></label>)}</div>
             <button type="submit">잔량 적용 후 이동량 확인</button>
            </fieldset></form>}
          {moveList&&selected?.sources&&selected.destinations&&<form key={selected.part}
            onSubmit={e=>{e.preventDefault();void routeTransfer(new FormData(e.currentTarget))}}>
            {selected.suggestion&&<p>추천 순서 · {selected.suggestion.map(s=>s.source+' → '+s.destination+' '+s.quantity.toLocaleString()+'개').join(' / ')}</p>}
            <fieldset disabled={disabled}><legend>이번 이동 경로 지정</legend><div className="erp-field-grid">
              <label>출발 마감처<select aria-label="출발 마감처" name="source" defaultValue={selected.suggestion?.[0].source??""} required>
                <option value="" disabled>선택</option>
                {Object.entries(selected.sources).map(([name,qty])=><option key={name} value={name}>{name} · {qty.toLocaleString()}개 남음</option>)}
              </select></label>
              <label>도착 마감처<select aria-label="도착 마감처" name="destination" defaultValue={selected.suggestion?.[0].destination??""} required>
                <option value="" disabled>선택</option>
                {Object.entries(selected.destinations).map(([name,qty])=><option key={name} value={name}>{name} · {qty.toLocaleString()}개 필요</option>)}
              </select></label>
              <label>이동 수량<input name="quantity" type="number" defaultValue={selected.suggestion?.[0].quantity} min="1" step="1" required/></label>
            </div><button type="submit" disabled={busy}>이 경로로 로트 검토</button></fieldset>
          </form>}
          {workHistory.length>0&&<details open={historyOpen||!!unfinished.length} onToggle={e=>openHistory(e.currentTarget.open)}><summary>저장된 ERP 작업 {workHistory.length}건 · 진행 중 {unfinished.length}건</summary><section ref={historySection} tabIndex={-1} className="erp-history" aria-label="저장된 ERP 작업"><h3>저장된 ERP 작업</h3><div className="table-wrap"><table>
            <thead><tr><th>품번</th><th>상태</th><th>마지막으로 저장한 전표</th><th>작업</th></tr></thead>
            <tbody>{[...workHistory].sort((a,b)=>Number(unfinished.includes(b))-Number(unfinished.includes(a))||Number(b.part===selected?.part)-Number(a.part===selected?.part)).map(work=>{
              const last=work.result?.documents.at(-1);
              return <tr key={work.id}><td>{work.part}</td><td>{work.result&&work.status!=='stale'?resultLabel(work.result):
                statuses[work.status]??(work.status==='approved'?'실행 대기':work.status)}</td>
                <td>{last?stageNames[last.stage]+' '+last.number:'—'}</td>
                <td>{work.status!=='complete'&&work.status!=='stale'&&<Recovery work={work} busy={!configured||disabled} run={run} base={base} resume={()=>void resume(work)} update={async()=>{clearSelection();clearQueue();await refreshHistory();setComparison(await api<Comparison>(base))}}/>}</td>
              </tr>})}</tbody>
          </table></div></section></details>}
          {selected&&form&&!selectedWork&&<form ref={reviewForm} onInvalid={e=>{
            const field=e.target as HTMLElement;
            const group=field.closest('details');
            if(group) group.open=true;
          }} onSubmit={e=>{e.preventDefault();void submit(false)}}>
            <fieldset disabled={disabled||invalid}><legend>원입고 로트</legend>
              <p>ERP 반품 가능 수량과 생산일자를 조회합니다. 로트 재고표가 있으면 창고별 재고도 함께 확인합니다.</p>
              <div className="erp-actions">{moveList&&<button type="button" className="primary" disabled={!configured||disabled} onClick={()=>void autoFill()}>로트·거래처 자동 채우기</button>}<button type="button" disabled={!configured||busy} onClick={()=>void findLots()}>ERP에서 원입고 로트 찾기</button></div>
              {autoNote&&<p>{autoNote}</p>}
              {candidates&&(candidates.length?<div className="table-wrap"><table>
                <thead><tr><th>전표번호</th><th>로트</th><th>원입고일</th><th>원입고 수량</th><th>반품 가능 수량</th><th>선택</th></tr></thead>
                <tbody>{candidates.map(candidate=><tr key={candidate.receipt+'-'+candidate.line}><td>{candidate.receipt}</td>
                  <td>{candidate.lot}</td><td>{candidate.lot_date}</td><td>{candidate.received.toLocaleString()}개</td>
                  <td>{candidate.returnable===undefined?'조회 전':candidate.returnable.toLocaleString()+'개'}</td>
                  <td><button type="button" disabled={!form.source_code||candidate.returnable===0||
                    form.lots.some(lot=>lot.receipt===candidate.receipt&&lot.lot===candidate.lot)}
                    onClick={()=>void chooseLot(candidate)}>확인 후 사용</button></td>
                </tr>)}</tbody></table></div>:<p role="status">ERP에서 일치하는 원입고를 찾지 못했습니다.</p>)}
              <details className="erp-transaction-fields" open={!!autoNote&&(!form.destination_code||!form.operator)}><summary>{moveList?'ERP 거래처 번호':'ERP 거래처 번호 및 반품 담당자'}</summary><div className="erp-field-grid">
                <label>기존 ERP 거래처명<input value={form.source_name} readOnly/></label>
                <label>새 ERP 거래처명<input required value={form.destination_name} onChange={e=>update('destination_name',e.target.value)}/></label>
                <label>기존 ERP 거래처 번호<input required inputMode="numeric" pattern="[0-9]+" value={form.source_code} onChange={e=>update('source_code',e.target.value)}/></label>
                <label>새 ERP 거래처 번호<input required inputMode="numeric" pattern="[0-9]+" value={form.destination_code} onChange={e=>update('destination_code',e.target.value)}/></label>
                {!moveList&&<label>반품 담당자<input required value={form.operator} onChange={e=>update('operator',e.target.value)}/></label>}
              </div></details>
              {form.lots.map((item,index)=><fieldset key={index}><legend>원입고 {index+1}</legend><div className="erp-field-grid">
                <label>전표번호<input required value={item.receipt} onChange={e=>updateLot(index,'receipt',e.target.value)}/></label>
                <label>행 번호<input required inputMode="numeric" value={item.line} onChange={e=>updateLot(index,'line',e.target.value)}/></label>
                <label>로트번호<input required value={item.lot} onChange={e=>updateLot(index,'lot',e.target.value)}/></label>
                <label>로트 날짜<input required type="date" value={item.lot_date} onChange={e=>updateLot(index,'lot_date',e.target.value)}/></label>
                <label>생산일자<input required type="date" value={item.production_date} onChange={e=>updateLot(index,'production_date',e.target.value)}/></label>
                <label>반품 가능 수량<input required type="number" min="1" max="999999" value={item.returnable} onChange={e=>updateLot(index,'returnable',e.target.value)}/></label>
              </div>{form.lots.length>1&&<button type="button" onClick={()=>{setForm({...form,lots:form.lots.filter((_,i)=>i!==index)});setPlan(undefined)}}>이 로트 빼기</button>}</fieldset>)}
              <div className="erp-actions"><button type="button" disabled={form.lots.length>=30} onClick={()=>{setForm({...form,lots:[...form.lots,newLot()]});setPlan(undefined)}}>로트 추가</button><button type="submit">입력한 로트 검토</button></div>
            </fieldset>
            {plan?.status==='blocked'&&<p role="status">로트 수량이 {plan.shortage?.toLocaleString()}개 부족합니다.</p>}
            {plan?.status==='review'&&<>
              <h3>ERP에 적용할 수량</h3>
              <div className="table-wrap"><table><thead><tr><th>원입고 전표</th><th>로트</th><th>발주·납품·입고·반품일</th><th>생산일자</th><th>수량</th></tr></thead>
                <tbody>{plan.jobs.map(job=><tr key={job.receipt+'-'+job.lot}><td>{job.receipt}</td><td>{job.lot}</td><td>{job.lot_date}</td><td>{job.production_date}</td><td>{job.quantity.toLocaleString()}개</td></tr>)}</tbody>
              </table></div>

            </>}
          </form>}
          {result&&<section className="erp-result" aria-label="ERP 처리 결과"><h3 ref={resultTitle} tabIndex={-1}>{partial?'이번 경로 완료 · 추가 이동 필요':resultLabel(result)}</h3>
            {resultPart&&<p>품번 {resultPart}</p>}
            {result.message&&<p>{result.message}</p>}
            {receiptAwaitingReturn(result)&&<p>입고 전표 {receiptAwaitingReturn(result)?.number}의 저장을 확인했습니다. 처리 이력에서 남은 반품을 확인해 주세요.</p>}
            {result.stage&&<p>로트 {result.lot} · {stageNames[result.stage]} 단계{result.marker?' · 식별번호 '+result.marker:''}</p>}
            {result.actual&&<p>ERP 재조회 {quantities(result.actual)}</p>}
            {result.documents.length>0&&<div className="table-wrap"><table><thead><tr><th>로트</th><th>원입고</th><th>단계</th><th>확인한 전표번호</th></tr></thead>
              <tbody>{result.documents.map(item=><tr key={item.stage+'-'+item.number}><td>{item.lot}</td><td>{item.original}</td><td>{stageNames[item.stage]}</td><td>{item.number}</td></tr>)}</tbody>
            </table></div>}
          </section>}
        </section>
      </div>
    </div>
  </section>
}
