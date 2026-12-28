import {chromium} from 'playwright';
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {mkdtemp,rm} from 'node:fs/promises';
import {once} from 'node:events';
import os from 'node:os';
import path from 'node:path';
import {fileURLToPath} from 'node:url';

const workbook=process.argv[2];
assert.ok(workbook,'Pass the November ERP move list workbook path.');
const root=fileURLToPath(new URL('../../',import.meta.url));
const data=await mkdtemp(path.join(os.tmpdir(),'catalyst-erp-move-'));
const python=process.env.CATALYST_TEST_PYTHON??path.join(root,'.venv',process.platform==='win32'?'Scripts/python.exe':'bin/python');
const server=spawn(python,['-m','backend.launcher','--erp-only','--data-dir',data,'--no-browser'],{cwd:root,windowsHide:true});
const stopped=once(server,'exit');
let browser;
let url;
let token;
try {
  url=await new Promise((resolve,reject)=>{
    const timer=setTimeout(()=>reject(new Error('ERP move launcher did not start')),25000);
    server.stdout.on('data',buffer=>{
      const found=String(buffer).match(/CATALYST_URL=(http:\/\/127\.0\.0\.1:\d+)/);
      if(found){clearTimeout(timer);resolve(found[1])}
    });
    server.once('error',e=>{clearTimeout(timer);reject(e)});
    stopped.then(([code])=>{clearTimeout(timer);reject(new Error(`Launcher exited ${code}`))});
  });
  browser=await chromium.launch({channel:'msedge',headless:true});
  const page=await browser.newPage({viewport:{width:1920,height:1080}});
  page.setDefaultTimeout(8000);
  token=(await (await page.request.get(url+'/api/session')).json()).token;
  const errors=[];
  page.on('pageerror',e=>errors.push(e.message));
  await page.goto(url+'#erp-move');
  await page.getByLabel('마감월',{exact:true}).fill('2026-10');
  const fakeFile=name=>({name,mimeType:'application/octet-stream',buffer:Buffer.from('mock')});
  const um=page.getByLabel('유미코아 최종 마감',{exact:true});
  const erp=page.getByLabel('거래처별 ERP 입고현황',{exact:true});
  const finalFlag=page.getByRole('checkbox',{name:/유미코아 2차 수량/});
  const openFiles=page.getByRole('button',{name:'마감자료로 이동 목록 만들기'});
  const compare=page.getByRole('button',{name:'2026-10 마감처 비교'});
  await openFiles.click();
  await um.setInputFiles(fakeFile('first.xlsx'));
  assert.equal(await finalFlag.isChecked(),false);
  await finalFlag.check();
  await um.setInputFiles(fakeFile('final.xlsx'));
  assert.equal(await finalFlag.isChecked(),false);
  await erp.setInputFiles(fakeFile('erp.xlsx'));
  await page.getByRole('button',{name:'자료 선택 접기'}).click();
  await openFiles.click();
  assert.equal(await um.evaluate(el=>el.files[0]?.name),'final.xlsx');
  assert.equal(await erp.evaluate(el=>el.files[0]?.name),'erp.xlsx');
  await page.getByRole('button',{name:'erp.xlsx 선택 해제'}).click();
  assert.equal(await compare.isEnabled(),false);
  await erp.setInputFiles(fakeFile('erp.xlsx'));
  const uploaded=[];
  await page.route('**/api/months/2026-10/erp-corrections/files/*',route=>{
    const args=new URL(route.request().url()).searchParams;
    uploaded.push([args.get('filename'),args.get('um_final')]);
    return route.fulfill({json:{id:'mock'}});
  });
  await page.route('**/api/months/2026-10/erp-corrections/build',route=>route.fulfill({json:{rows:[],ready:true,source_id:'mock'}}));
  await finalFlag.check();
  await compare.click();
  await page.getByRole('button',{name:'자료 변경·다시 대조'}).waitFor();
  assert.deepEqual(uploaded,[['final.xlsx','true'],['erp.xlsx',null]]);
  await page.getByLabel('ERP 마감처 이동 목록 엑셀').setInputFiles(workbook);
  await page.getByRole('alert').filter({hasText:'연월이 다릅니다'}).waitFor();
  await page.getByLabel('마감월',{exact:true}).fill('2026-11');
  await page.getByLabel('ERP 마감처 이동 목록 엑셀').setInputFiles(workbook);
  await page.getByRole('button',{name:'변경 대상 18',exact:true}).waitFor();
  assert.equal(await page.getByRole('button',{name:'ERP 반영 실행'}).isEnabled(),false);
  await page.getByRole('button',{name:'확인 필요 1',exact:true}).click();
  await page.getByRole('button',{name:/R60028957-2JAF0/}).click();
  await page.getByLabel('출발 마감처',{exact:true}).selectOption('기아(주)-광주');
  await page.getByLabel('도착 마감처',{exact:true}).selectOption('현대글로비스(주)');
  await page.getByLabel('이동 수량',{exact:true}).fill('541');
  await page.getByRole('button',{name:'이 경로로 로트 검토'}).click();
  await page.getByRole('alert').filter({hasText:'이내로 입력'}).waitFor();
  await page.getByLabel('이동 수량',{exact:true}).fill('540');
  await page.getByRole('button',{name:'이 경로로 로트 검토'}).click();
  await page.getByRole('heading',{name:/R60028957-2JAF0.*540개/}).waitFor();
  await page.getByText('전체 이동 완료 후 목표',{exact:false}).waitFor();
  assert.equal(await page.getByRole('button',{name:'ERP 반영 실행'}).isEnabled(),false);
  await page.route('**/api/months/2026-11/erp-corrections/*/source-lots', route=>route.fulfill({json:{
    source_code:'11008',lots:[
      {receipt:'202611020001',line:'1',lot:'261102',lot_date:'2026-11-02',production_date:'',received:540},
      {receipt:'202611030001',line:'1',lot:'261103',lot_date:'2026-11-03',production_date:'',received:540},
    ],
  }}));
  await page.route('**/api/months/2026-11/erp-corrections/*/check-lot', route=>{
    const input=route.request().postDataJSON();
    assert.equal(input.source_code,'11008');
    return route.fulfill({json:input.lot==='261102'?{returnable:0,production_date:''}:
      {returnable:540,production_date:'2026-11-02'}});
  });
  const connection=await page.request.post(url+'/api/erp-corrections/connection',{
    headers:{origin:url,'x-session-token':token},data:{url:'http://erp.example.test'},
  });
  assert.equal(connection.status(),200);
  await page.reload();
  await page.getByLabel('마감월',{exact:true}).fill('2026-11');
  await page.getByRole('button',{name:/R60028957-2JAF0/}).click();
  await page.getByRole('button',{name:'ERP에서 원입고 로트 찾기'}).click();
  const used=page.getByRole('row').filter({hasText:'202611020001'});
  await used.getByRole('button',{name:'확인 후 사용'}).click();
  await used.getByRole('cell',{name:'0개',exact:true}).waitFor();
  assert.equal(await used.getByRole('button',{name:'확인 후 사용'}).isEnabled(),false);
  const available=page.getByRole('row').filter({hasText:'202611030001'});
  await available.getByRole('button',{name:'확인 후 사용'}).click();
  await page.waitForFunction(()=>[...document.querySelectorAll('label')].some(
    label=>label.textContent==='반품 가능 수량'&&label.querySelector('input')?.value==='540'));
  assert.equal(await page.getByLabel('생산일자',{exact:true}).inputValue(),'2026-11-02');
  assert.equal((await page.request.get(url+'/api/months')).status(),404);
  // Never connect a test to a production ERP. Intercept all simulated saves.
  await page.route('**/api/months/2026-11/erp-corrections/*/execute',route=>route.fulfill({json:{status:'complete',documents:[]}}));
  await page.locator('details.erp-transaction-fields').evaluate(t=>t.open=true);
  await page.getByLabel('새 ERP 거래처 번호',{exact:true}).fill('12345');
  await page.getByLabel('반품 담당자',{exact:true}).fill('검토');
  const submit=page.getByRole('button',{name:'입력한 로트 검토'});
  const execute=page.getByRole('button',{name:/ERP 반영 실행/});
  await submit.click();
  await page.getByRole('heading',{name:'ERP에 적용할 수량'}).waitFor();
  assert.equal(await execute.isEnabled(),true);
  await page.getByRole('searchbox').fill('NO-SUCH-PART');
  await page.getByText('검색 조건에 맞는 품목이 없습니다.').waitFor();
  assert.equal(await execute.isEnabled(),false);
  assert.equal(await submit.count(),0);
  await page.getByRole('searchbox').fill('');
  await page.getByRole('button',{name:/R60028957-2JAF0/}).click();
  const recommended={source_code:'11008',destination_code:'12345',lots:[
      {receipt:'202611030001',line:'1',lot:'261103',lot_date:'2026-11-03',production_date:'2026-11-02',returnable:540,warehouse:'테스트',price:30}],
      shortage:0,omitted:[],stock:true};
  await page.route('**/api/months/2026-11/erp-corrections/*/recommend?*',route=>route.fulfill({json:recommended}));
  await page.getByRole('button',{name:'로트·거래처 자동 채우기'}).click();
  await page.getByRole('heading',{name:'ERP에 적용할 수량'}).waitFor();
  assert.equal(await execute.isEnabled(),true);
  // A second local window changes the same route while the first is editing.
  const changeRoute=async quantity=>{
    const endpoint=url+'/api/months/2026-11/erp-corrections/R60028957-2JAF0/route';
    const headers={origin:url,'x-session-token':token};
    assert.equal((await page.request.delete(endpoint,{headers})).status(),200);
    const changed=await page.request.post(endpoint,{headers,data:{source:'기아(주)-광주',destination:'현대글로비스(주)',quantity}});
    assert.equal(changed.status(),200);
  };
  await changeRoute(300);
  const rejected=page.waitForResponse('**/R60028957-2JAF0/preview');
  await submit.click();
  assert.equal((await rejected).status(),409);
  await page.getByRole('alert').filter({hasText:'수량이 바뀌었습니다'}).waitFor();
  assert.equal(await execute.isEnabled(),false);
  await page.getByRole('button',{name:/2JAF0.*300개/}).waitFor();
  await changeRoute(540);
  await page.getByLabel('ERP 마감처 이동 목록 엑셀').setInputFiles(workbook);
  await page.getByRole('button',{name:/2JAF0.*540개/}).click();
  await page.getByRole('button',{name:'로트·거래처 자동 채우기'}).click();
  await page.getByRole('heading',{name:'ERP에 적용할 수량'}).waitFor();
  assert.equal(await execute.isEnabled(),true);
  await page.getByLabel('ERP 마감처 이동 목록 엑셀').setInputFiles({name:'교체.xlsx',mimeType:'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',buffer:Buffer.from('bad')});
  await page.getByRole('alert').filter({hasText:'열 수 없는'}).waitFor();
  assert.equal(await execute.isEnabled(),false);
  assert.equal(await submit.count(),0);
  await page.getByRole('button',{name:'기존 자료 다시 선택'}).click();
  const chk=page.getByRole('checkbox',{name:/2JAF0 연속 처리/});
  await chk.check();
  await page.getByRole('button',{name:/선택 1건 로트 자동 검토/}).click();
  await page.getByRole('button',{name:/검토한 1개 경로 ERP 연속 반영/}).click();
  await page.getByText(/선택한 경로 1건 중 1건 완료/).waitFor();
  const submitted=[];
  await page.route('**/api/months/2026-11/erp-corrections/*/execute',route=>{
    assert.match(route.request().postDataJSON().reviewed.selection_id,/^[a-f0-9]{64}$/);
    submitted.push(route.request().url().split('/').at(-2))
    return route.fulfill({json:{status:submitted.length===1?'complete':'needs_check',stage:'return',documents:[]}})
  });
  for(const suffix of ['2JBA0','03HH0','04JF0']){
    await page.getByRole('checkbox',{name:new RegExp(suffix+' 연속 처리')}).check()
  }
  await page.getByRole('button',{name:/선택 3건 로트 자동 검토/}).click()
  await page.getByRole('button',{name:/검토한 3개 경로 ERP 연속 반영/}).click()
  await page.getByText(/선택한 경로 3건 중 1건 완료/).waitFor()
  assert.deepEqual(submitted,['R60028957-2JBA0','R60028533-03HH0'])
  let count=0;
  await page.route('**/api/months/2026-11/erp-corrections/*/execute',route=>++count===1
    ?route.fulfill({json:{status:'complete',documents:[]}})
    :route.fulfill({status:409,json:{code:'ERP_PLAN_CHANGED',message:'두 번째 품번의 수량이 달라졌습니다.'}}));
  for(const suffix of ['2JBA0','03HH0','04JF0']){
    await page.getByRole('checkbox',{name:new RegExp(suffix+' 연속 처리')}).check();
  }
  await page.getByRole('button',{name:/선택 3건 로트 자동 검토/}).click();
  await page.getByRole('button',{name:/검토한 3개 경로 ERP 연속 반영/}).click();
  await page.getByRole('alert').filter({hasText:'두 번째 품번'}).waitFor();
  assert.match(await page.locator('#erp-action-state').innerText(),/연속 처리 중단.*3건 중 1건 완료.*미완료 2건.*03HH0/);
  assert.equal(await page.getByText(/ERP 반영 완료/).count(),0);
  assert.equal(count,2);
  if(process.argv[3]){
    await page.getByRole('button',{name:'기존 목록과 최신 ERP 대조'}).click();
    await page.getByLabel('거래처별 ERP 입고현황').setInputFiles(process.argv[3]);
    await page.getByRole('button',{name:'2026-11 마감처 비교'}).click();
    await page.getByRole('button',{name:'일치 19',exact:true}).waitFor({timeout:30000});
  }
  if(process.argv[4]){
    await page.getByRole('button',{name:'자료 변경·다시 대조'}).click();
    await page.getByLabel('거래처별 ERP 입고현황').setInputFiles(process.argv[4]);
    await page.getByLabel('희성 일일관리·마감').setInputFiles(process.argv[5]);
    await page.getByLabel('유미코아 최종 마감').setInputFiles(process.argv[6]);
    await page.getByText(/보조자료 · 창고/).click();
    await page.getByLabel('구형 자료용 전월 이월표').setInputFiles(process.argv[8]??workbook);
    if(process.argv[7]) await page.getByLabel('모비스 유상판매현황',{exact:true}).setInputFiles(process.argv[7]);
    await page.getByRole('button',{name:'2026-11 마감처 비교'}).click();
    await page.getByRole('button',{name:'변경 대상 19',exact:true}).waitFor({timeout:35000});
    await page.getByRole('button',{name:/08510/}).click();
    await page.getByText(/추가 입고 648개/).waitFor();
    await page.getByRole('button',{name:'이동 제외 7',exact:true}).click();
    await page.getByText(/마감 후 입고 153개/).waitFor();
    await page.getByText(/모비스 미등록 · 마감 0개/).waitFor();
    assert.equal(await execute.isEnabled(),false);
    const attention=process.argv[7]?3:16;
    await page.getByRole('button',{name:'확인 필요 '+attention,exact:true}).click()
    await page.getByRole('button',{name:/2JBL0/}).click()
    assert.equal(await page.getByLabel(/광주 · 최대/).inputValue(),'47');
    assert.equal(await page.getByLabel(/울산 · 최대/).inputValue(),'2');
    await page.getByRole('button',{name:'잔량 적용 후 이동량 확인'}).click()
    await page.getByRole('heading',{name:/2JBL0.*139개/}).waitFor()
    await page.getByRole('button',{name:'잔량 다시 배정'}).click();
    await page.getByLabel(/광주 · 최대/).fill('47');
    await page.getByLabel(/울산 · 최대/).fill('2');
    await page.getByRole('button',{name:'잔량 적용 후 이동량 확인'}).click();
    await page.getByRole('heading',{name:/2JBL0.*139개/}).waitFor();
    await page.getByRole('button',{name:'확인 필요 '+(attention-1),exact:true}).click()
    await page.getByRole('button',{name:/2SBP0/}).click();
    assert.equal(await execute.isEnabled(),false);
    await page.getByRole('button',{name:'추가 입고 40개 유지 후 이동량 확인'}).click();
    await page.getByRole('heading',{name:/2SBP0.*9개/}).waitFor();
    assert.equal(await execute.isEnabled(),false);
    await page.getByRole('button',{name:'잔량 다시 배정'}).click();
    await page.getByRole('button',{name:'추가 입고 40개 유지 후 이동량 확인'}).waitFor();
    assert.equal(await execute.isEnabled(),false);
    if(process.env.ERP_QA_IMAGE) await page.screenshot({path:process.env.ERP_QA_IMAGE});
  }
  assert.deepEqual(errors,[]);
  await page.getByRole('button',{name:'프로그램 종료'}).click();
  const [code]=await stopped;
  assert.equal(code,0);
  console.log('November workbook import, month validation, routing and windowless app mode verified');
} finally {
  if(server.exitCode===null&&url&&token){
    await fetch(url+'/api/shutdown',{method:'POST',headers:{origin:url,'x-session-token':token}});
    await stopped;
  } else if(server.exitCode===null) server.kill();
  await browser?.close();
  await rm(data,{recursive:true,force:true,maxRetries:8}).catch(error=>console.error(error.message));
}
