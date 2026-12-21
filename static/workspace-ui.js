// Keep the original form handlers; these additions affect presentation only.
const titleNode=document.getElementById('workspace-page-title');
function designTitle(){if(titleNode.textContent==='创作工作台')titleNode.textContent='AI剪辑工作台'}
new MutationObserver(designTitle).observe(titleNode,{childList:true});designTitle();

document.querySelector('.credits-notice').textContent='新手礼包每位用户限购一次；当前为内测阶段，真实支付暂未开放。';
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
// Show each item from the same quote used by the submission check.
const billingRuleNode=document.getElementById('billing-rule');
const billingRuleCard=document.createElement('section');billingRuleCard.className='design-rate-card';billingRuleCard.setAttribute('aria-label','当前模式计费说明');billingRuleNode.after(billingRuleCard);
function renderDesignRateCard(){
 const billing=estimateBilling();const head=document.createElement('div');head.className='design-rate-head';const title=document.createElement('strong');title.textContent=billing.title;const caption=document.createElement('span');caption.textContent=billing.known?'本次计费明细':'待上传素材核算';head.append(title,caption);
 const lines=document.createElement('dl');lines.className='design-rate-lines';
 billing.breakdown.forEach(item=>{const row=document.createElement('div');const label=document.createElement('dt');const value=document.createElement('dd');const amount=document.createElement('b');const detail=document.createElement('small');label.textContent=item.label;amount.textContent=`${item.amount} 积分`;detail.textContent=item.detail;value.append(amount,detail);row.append(label,value);lines.append(row)});
 const note=document.createElement('p');note.className='design-rate-note';note.textContent=billing.known?'按素材与目标成片核算；敏感内容检测为可选项，3积分/单。':'上传素材后显示完整预计消耗，当前仅展示起价。';
 const rules=document.createElement('details');rules.className='design-rate-rules';const summary=document.createElement('summary');summary.textContent='查看完整计费规则';const copy=document.createElement('p');copy.textContent=billing.rule;rules.append(summary,copy);
 billingRuleCard.replaceChildren(head,lines,note,rules);
}
new MutationObserver(renderDesignRateCard).observe(billingRuleNode,{childList:true});renderDesignRateCard();

// The gift entry uses the same real plan endpoint as the account center.
async function openWorkspaceGift() {
  const dialog = document.getElementById('gift-dialog');
  const container = document.getElementById('workspace-gift-plans');
  container.textContent = '正在读取套餐…';
  dialog.showModal();
  try {
    const response = await fetch('/api/credits/plans', {credentials: 'same-origin'});
    if (!response.ok) throw new Error('套餐读取失败');
    const data = await response.json();
    const table = document.createElement('table');
    const head = table.createTHead().insertRow();
    ['套餐', '价格', '积分', '可用性参考'].forEach(text => {
      const cell = document.createElement('th');
      cell.textContent = text;
      head.append(cell);
    });
    const body = table.createTBody();
    (data.memberships || []).forEach(plan => {
      const row = body.insertRow();
      const name = plan.name + (plan.purchase_limit === 1 ? '（每人限购一次）' : '');
      [name, `¥${plan.price_yuan}`, String(plan.credits), planUsability(plan.credits)].forEach(text => {
        row.insertCell().textContent = text;
      });
    });
    const referenceNote=document.createElement('p');referenceNote.className='plan-usage-note';referenceNote.textContent='素材10分钟内、未开启敏感检测的基础用量，各项不能相加；不含超额及字幕识别费用。';
    const tableWrap=document.createElement('div');tableWrap.className='gift-plans-table';tableWrap.append(table);container.replaceChildren(tableWrap,referenceNote);
  } catch {
    container.textContent = '套餐暂时无法加载，请稍后再试。';
  }
}
