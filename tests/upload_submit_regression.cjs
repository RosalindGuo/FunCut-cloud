const fs=require('fs'),vm=require('vm'),assert=require('assert');
const source=fs.readFileSync('static/app.js','utf8');
const code=source.slice(source.indexOf('$("#job-form").addEventListener("submit"'),source.indexOf('\nfunction watchJob'));
(async()=>{for(const scenario of ['valid','missing-control','bad-library']){
 let handler,posts=0,alerts=[];const button={};const field={value:'1',checked:false,files:[]};
 const form=new Proxy({}, {get:(_,name)=>scenario==='missing-control'&&name==='source_audio'?undefined:field});
 const ctx={currentUser:{},currentCredits:{balance:100},estimateBilling:()=>({amount:1}),activeJobStatus:null,orderedVideoFiles:[],FormData:class{append(){}},selectedBgmSource:()=>scenario==='bad-library'?'library':'none',currentBgmTrack:()=>null,currentMode:()=> 'plot',updateLaunchSummary:()=>{button.disabled=ctx.activeJobStatus==='uploading'},alert:m=>alerts.push(m),apiFetch:async()=>{posts++;return{ok:true,json:async()=>({id:'test'})}},watchJob:()=>{},refreshJobList:()=>{},$:sel=>sel==='#job-form'?{addEventListener:(_,fn)=>handler=fn}:button};
 vm.runInNewContext(code,ctx);await handler({preventDefault(){},target:form});
 assert.equal(posts,scenario==='valid'?1:0);assert.equal(alerts.length,scenario==='valid'?0:1);assert.notEqual(ctx.activeJobStatus,'uploading');assert.equal(button.disabled,false);console.log(scenario,'PASS');
}})().catch(e=>{console.error(e);process.exit(1)});
