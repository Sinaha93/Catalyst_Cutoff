import {useState} from 'react'
import {api,upload} from './api'
import type {Comparison,Work,Result} from './ERPCorrections'

type Shared={base:string;busy:boolean;run:(label:string,fn:()=>Promise<void>)=>Promise<void>}
const labels:Record<string,string>={hs:'희성 일일관리·마감',um:'유미코아 최종 마감',erp:'거래처별 ERP 입고현황',carry:'구형 자료용 전월 이월표',stock:'창고별 LOT 수불',price:'해당 월 구매단가등록',mobis:'모비스 유상판매현황'}
export function ERPInputs({base,busy,run,data,reset,commit,month}:Shared&{data?:Comparison;reset:()=>void;commit:(x:Comparison)=>void;month:string}){
 const [files,set]=useState<Record<string,File>>({})
 const [fileReset,resetInput]=useState<Record<string,number>>({})
 const [umFinal,setUmFinal]=useState(false)
 const [refresh,setRefresh]=useState(false)
 const [open,show]=useState(false)
 const [rev,key]=useState(0)
 const legacy=!!data?.legacy
 const reload=refresh&&legacy
 function file(role:string){
  function selectFile(f?:File){
   if(role==='um')setUmFinal(false)
   if(!f)resetInput(previous=>({...previous,[role]:(previous[role]??0)+1}))
   reset()
   set(previous=>{
    const next={...previous}
    if(f)next[role]=f
    else delete next[role]
    return next
   })
  }
  return <div key={role}>
   <label>{labels[role]}<input key={fileReset[role]??0} type="file" accept={role==='hs'?'.xlsx,.xlsm':'.xlsx'} disabled={busy} onChange={e=>selectFile(e.target.files?.[0])}/></label>
   {files[role]&&<button type="button" aria-label={files[role].name+' 선택 해제'} onClick={()=>selectFile()}>선택 해제</button>}
  </div>
 }
 async function compare(){
  reset()
  await run('자료를 검산하고 거래처별 이동량을 계산하고 있습니다.',async()=>{
   const inputs:Record<string,string>={}
   for(const [role,f] of Object.entries(files)){
    if(reload&&['hs','um','carry','mobis'].includes(role))continue
    const confirm=role==='um'&&umFinal?'&um_final=true':''
    inputs[role]=(await upload<{id:string}>(base+'/files/'+role+'?filename='+encodeURIComponent(f.name)+confirm,f)).id
   }
   const next=await api<Comparison>(base+'/build','POST',{refresh:reload,current_id:data?.source_id??'',inputs},90000)
   commit(next);set({});setUmFinal(false);setRefresh(false);key(v=>v+1);show(false)
  })
 }
 return <div className="move-input">
  <div className="move-source-head">
   <button className={data?.ready||open?undefined:"primary"} disabled={busy} type="button" onClick={()=>show(!open)}>{open?'자료 선택 접기':data?.ready?'자료 변경·다시 대조':'마감자료로 이동 목록 만들기'}</button>
   {legacy&&<button type="button" disabled={busy} onClick={()=>{show(true);setRefresh(true)}}>기존 목록과 최신 ERP 대조</button>}
   {data?.ready&&<small>{data.legacy?'기존 이동 목록':('희성 '+(data.inputs?.hs?'등록':'미비교')+' · 유미코아 '+(data.inputs?.um?'등록':'미비교'))} · {data.inputs?.stock?'LOT 수불 등록':'LOT 수불 미등록'} · {data.inputs?.price?'단가표 등록':'원입고 단가 기준'}</small>}
  </div>
  <fieldset hidden={!open} key={rev} disabled={busy}>
   {legacy&&<label><input type="checkbox" checked={reload} onChange={e=>setRefresh(e.target.checked)}/> 기존 이동 목표 유지 · 최신 ERP만 다시 대조</label>}
   <p>{month} 기준으로 저장한 엑셀을 선택하세요. {reload?'기존 목표와 새 입고현황을 비교합니다.':'희성·유미코아 중 한 곳 이상과 거래처별 ERP 입고현황이 필요합니다.'} ERP 엑셀에 조회 기간이 없으므로 선택한 마감월을 적용합니다.</p>
   <div className="move-files"><div hidden={reload}>{file('hs')}</div><div hidden={reload}>{file('um')}</div>{file('erp')}</div>
   {!reload&&files.um&&<label><input type="checkbox" checked={umFinal} onChange={e=>setUmFinal(e.target.checked)}/> 유미코아 2차 수량이 전부 빈칸이며 이 파일이 최종본임을 확인했습니다.</label>}
   <details><summary>보조자료 · 창고 재고 및 단가 검증{!reload?' · 전월 이월 · 모비스':''}</summary>
    <div className="move-files">{file('stock')}{file('price')}<div hidden={reload}>{file('carry')}</div><div hidden={reload}>{file('mobis')}</div></div>
    {!reload&&<p>모비스로만 입고된 유미코아 품번은 당월 유상판매 수량까지 일치하면 기존 마감처를 유지합니다.</p>}
    <small>단가표는 품번·단가 두 열입니다. 전월 이월표에는 전월 마감 보고서(미정산품목) 또는 ‘보고서용 전월 이월’ 시트가 있는 기존 목록을 넣으세요. 희성 일일관리의 전월이월 시트가 우선입니다.</small>
   </details>
   <button className="primary" type="button" disabled={!files.erp||(!reload&&!files.hs&&!files.um)} onClick={compare}>{month} 마감처 비교</button>
  </fieldset>
  {!!data?.notes?.length&&<details className="move-notes"><summary>이동 제외·전월 이월 참고 {data.notes.length}건</summary>{data.notes.map((s,i)=><p key={i}>{s}</p>)}</details>}
 </div>
}

type Diagnosis=Result&{source:string;destination:string;quantity:number;waiting:number;done:number;pending?:string;can_resume:boolean;expected:Record<string,number>}
const stage:Record<string,string>={order:'발주',delivery:'납품',receipt:'입고',return:'반품'}
const fmt=(x:Record<string,number>)=>Object.entries(x).map(([k,n])=>k+' '+n.toLocaleString()).join(' / ')||'0개'
export function Recovery({work,base,run,busy,resume,update}:Shared&{work:Work;resume:()=>void;update:()=>Promise<void>}){
 const [diagnosis,set]=useState<Diagnosis>()
 const [note,write]=useState('')
 const [choice,choose]=useState('link')
 const check=(action:string)=>run('전표와 거래처별 수량을 확인합니다. 새 전표를 저장하지 않습니다.',async()=>{
  set(undefined)
  const r=await api<Diagnosis>(base+'/history/'+work.id+'/verify','POST',{action,document:note},180000)
  set(r);write('');await update()
 })
 return <div>
  <button type="button" disabled={busy} onClick={()=>check('inspect')}>ERP 상태만 조회</button>
  {diagnosis&&<div className="move-recovery">
   <b>{work.part} · {diagnosis.source} → {diagnosis.destination} {diagnosis.quantity}개</b>
   <p>반품 완료 {diagnosis.done}개 · 입고 후 미반품 {diagnosis.waiting}개</p>
   <p>현재 ERP {fmt(diagnosis.actual??{})}<br/>저장 기록 기준 {fmt(diagnosis.expected)}</p>
   {diagnosis.can_resume?<button type="button" disabled={busy} onClick={()=>{set(undefined);resume()}}>확인한 작업의 남은 단계 저장</button>:<p>{diagnosis.pending?stage[diagnosis.pending]+' 저장 결과를 확인해 주세요.':'수량 차이로 재개를 중지했습니다.'}</p>}
   <details><summary>전표 연결·수동 복구 확인</summary>
    <p>저장 응답이 끊긴 전표는 ERP 전용 창에서 해당 전표를 열고 번호를 입력하세요. 수동 완료·취소는 모든 관련 전표를 직접 확인한 뒤 근거를 입력하세요. 프로그램은 ERP를 변경하지 않고 기록과 순입고를 확인합니다.</p>
    <select value={choice} onChange={e=>{choose(e.target.value);write('')}}><option value="link">기존 전표 연결</option><option value="close">수동 완료 확인</option><option value="cancel" disabled={!!diagnosis.pending}>취소·원상복구 확인</option></select>
    <input placeholder={choice==='link'?'전표번호':'조치한 전표번호와 사유'} maxLength={140} value={note} onChange={e=>write(e.target.value)}/>
    <button disabled={busy||!note.trim()||(choice==='link'&&!diagnosis.pending)||(choice==='cancel'&&!!diagnosis.pending)} type="button" onClick={()=>check(choice)}>대조 후 처리 기록 갱신</button>
   </details>
  </div>}
 </div>
}
