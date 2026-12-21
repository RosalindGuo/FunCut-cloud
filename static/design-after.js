// Keep the original form handlers; these additions affect presentation only.
const titleNode=document.getElementById('workspace-page-title');
function designTitle(){if(titleNode.textContent==='创作工作台')titleNode.textContent='AI剪辑工作台'}
new MutationObserver(designTitle).observe(titleNode,{childList:true});designTitle();
document.querySelector('.launch-note').textContent='设计预览不提交任务，不调用模型、不扣积分。';
document.querySelector('.credits-notice').textContent='套餐已按新积分方案展示。新手礼包每位用户限购一次，真实支付暂未开放。';
// The existing selector resolves an unchecked BGM source to none; show that actual default explicitly.
if(!document.querySelector('input[name="bgm_source_choice"]:checked'))document.querySelector('input[name="bgm_source_choice"][value="none"]').checked=true;
updateBgmSourcePanels();
function paintDesignRanges(){document.querySelectorAll('input[type="range"]').forEach(el=>{const lo=Number(el.min||0),hi=Number(el.max||100);const percent=hi>lo?Math.max(0,Math.min(100,(Number(el.value)-lo)/(hi-lo)*100)):0;el.style.setProperty('--range-progress',percent+'%')})}
document.addEventListener('input',paintDesignRanges);document.addEventListener('change',()=>requestAnimationFrame(paintDesignRanges));
new MutationObserver(paintDesignRanges).observe(document.getElementById('job-form'),{attributes:true,attributeFilter:['min','max','value'],subtree:true});paintDesignRanges();
// Presentation copy for existing modes, without adding configuration or changing defaults.
const designModeDescriptions={plot:'提炼冲突，串联精彩剧情',narration:'生成解说，讲好一个故事',beat:'跟随节奏，呈现视觉亮点',concat:'按序衔接，保留连贯剧情'};
document.querySelectorAll('.mode-option').forEach(card=>{if(card.querySelector('.mode-description'))return;const name=card.querySelector('input[name="mode"]').value;const detail=document.createElement('small');detail.className='mode-description';detail.textContent=designModeDescriptions[name];card.querySelector('strong').after(detail)});
// Render existing enhancement values as readable tags; original summary values stay authoritative.
const enhancementNode=document.getElementById('launch-enhancements');
function renderDesignEnhancements(){if(enhancementNode.querySelector('.design-enhancement-tag'))return;const parts=enhancementNode.textContent.split('、').map(x=>x.trim()).filter(Boolean);enhancementNode.replaceChildren(...parts.map(text=>{const tag=document.createElement('span');tag.className='design-enhancement-tag';tag.textContent=text;return tag}))}
new MutationObserver(renderDesignEnhancements).observe(enhancementNode,{childList:true});renderDesignEnhancements();
// Format the existing billing explanation without changing its source or calculation.
const billingRuleNode=document.getElementById('billing-rule');
const billingRuleCard=document.createElement('section');billingRuleCard.className='design-rate-card';billingRuleCard.setAttribute('aria-label','当前模式计费说明');billingRuleNode.after(billingRuleCard);
function renderDesignRateCard(){
 const billing=estimateBilling();const head=document.createElement('div');head.className='design-rate-head';const title=document.createElement('strong');title.textContent=billing.title;const caption=document.createElement('span');caption.textContent='计费说明';head.append(title,caption);
 const lines=document.createElement('dl');lines.className='design-rate-lines';
 billing.rule.split('，').filter(Boolean).forEach((part,i)=>{const row=document.createElement('div');const label=document.createElement('dt');const value=document.createElement('dd');label.textContent=part.startsWith('超出部分')?'超出部分':i===0?'基础计费':'计费方式';value.textContent=part.replace(/^超出部分/,'');row.append(label,value);lines.append(row)});
 billingRuleCard.replaceChildren(head,lines);
}
new MutationObserver(renderDesignRateCard).observe(billingRuleNode,{childList:true});renderDesignRateCard();
