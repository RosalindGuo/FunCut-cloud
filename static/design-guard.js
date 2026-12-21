// Preview-only fixtures: no account requests or task submissions leave this page.
(()=>{
 const json=(v,status=200)=>Promise.resolve(new Response(JSON.stringify(v),{status,headers:{'Content-Type':'application/json'}}));
 window.fetch=(url,options={})=>{
  const path=new URL(typeof url==='string'?url:url.url,location.href).pathname;
  const method=(options.method||'GET').toUpperCase();
  if(method!=='GET')return json({detail:'设计预览不执行账号操作或提交任务。'},403);
  if(path==='/api/bgm')return json(window.DESIGN_DATA.bgm);
  if(path==='/api/auth/me')return json({user:{id:0,phone:'',display_name:'设计预览（非真实账户）',role:'user',status:'active'},credits:{balance:0,frozen:0}});
  if(path==='/api/auth/phone/status')return json({enabled:false,test_mode:false,registration_review_required:false,message:'设计预览不提供账号登录。'});
  if(path==='/api/credits/me')return json({account:{balance:0,frozen:0},plans:window.DESIGN_DATA.plans,transactions:[]});
  if(path==='/api/jobs')return json([]);
  return json({detail:'预览未连接此接口。'},404);
 };
 document.addEventListener('submit',e=>{e.preventDefault();e.stopImmediatePropagation();const x=document.getElementById('design-message');x.hidden=false;x.textContent='这是设计预览：未上传素材、未创建任务、未扣积分。';setTimeout(()=>x.hidden=true,4000)},true);
})();
