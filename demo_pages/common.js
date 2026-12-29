// English lives in the HTML; `indonesian` overrides it per data-i18n key.
let lang='en';
function setupLanguage(indonesian,onChange){
  const nodes=[...document.querySelectorAll('[data-i18n]')];
  const english=new Map(nodes.map(node=>[node,node.textContent]));
  const choices=[...document.querySelectorAll('[data-lang]')];
  const apply=value=>{
    lang=value==='id'?'id':'en';
    document.documentElement.lang=lang;
    nodes.forEach(node=>{node.textContent=lang==='id'?indonesian[node.dataset.i18n]:english.get(node);});
    choices.forEach(choice=>choice.setAttribute('aria-pressed',String(choice.dataset.lang===lang)));
    try{localStorage.setItem('demo-lang',lang);}catch(error){}
    onChange();
  };
  choices.forEach(choice=>choice.addEventListener('click',()=>apply(choice.dataset.lang)));
  let saved=null;
  try{saved=localStorage.getItem('demo-lang');}catch(error){}
  apply(new URLSearchParams(location.search).get('lang')||saved);
}
function setupCopyButtons(){
  document.querySelectorAll('[data-copy]').forEach(button=>button.addEventListener('click',()=>{
    navigator.clipboard.writeText(document.getElementById(button.dataset.copy).textContent).then(()=>{
      button.textContent='✓';
      setTimeout(()=>{button.textContent=lang==='id'?'Salin':'Copy';},1200);
    });
  }));
}
