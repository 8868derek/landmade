const about = document.querySelector('#about');
const sectionButtons = [...document.querySelectorAll('.section-title')];
const assetList = document.querySelector('.asset-list');
let assetButtons = [];
const motion = matchMedia('(prefers-reduced-motion: reduce)');

function setExpanded(button, expanded) {
  button.setAttribute('aria-expanded', String(expanded));
  document.getElementById(button.getAttribute('aria-controls')).toggleAttribute('inert',!expanded);
}
function selectAsset(active) {
  for (const button of assetButtons) setExpanded(button, button === active);
}
for (const button of sectionButtons) {
  button.addEventListener('click', () => {
    for (const sectionButton of sectionButtons) setExpanded(sectionButton, sectionButton === button);
    if (button.dataset.section !== 'assets') selectAsset(null);
    about.dataset.section = button.dataset.section;
  });
}
function renderAboutContent(content) {
  const node = (tag, text) => Object.assign(document.createElement(tag), {textContent:text});
  for (const button of sectionButtons) {
    const key = button.dataset.section;
    button.textContent = content[key].title;
    document.querySelector('#' + key + '-content .translation').textContent = content[key].subtitle;
  }
  document.querySelector('.description').replaceChildren(...content.brand.paragraphs.map(text => node('p',text)));
  assetList.setAttribute('aria-label',content.assets.title);
  assetList.replaceChildren(...content.assets.items.map(({title,description},index) => {
    const id = 'asset-detail-' + (index+1);
    const row = node('li','');
    const button = node('button','');
    button.type = 'button';
    button.setAttribute('aria-expanded','false');
    button.setAttribute('aria-controls',id);
    button.append(node('span',title));
    const detail = node('div','');
    detail.className = 'asset-detail';
    detail.id = id;
    detail.setAttribute('inert','');
    detail.append(node('p',description));
    row.append(button,detail);
    const isExpanded = () => button.getAttribute('aria-expanded') === 'true';
    button.addEventListener('click', () => selectAsset(isExpanded() ? null : button));
    row.addEventListener('pointerleave', event => {
      if (event.pointerType === 'mouse' && isExpanded()) setExpanded(button,false);
    });
    return row;
  }));
  assetButtons = [...assetList.querySelectorAll('button')];
}
async function loadAboutContent() {
  async function read(url) {
    const response = await fetch(url);
    if (!response.ok) throw Error('文案读取失败');
    return response.json();
  }
  let warmed;
  try {
    const entry = JSON.parse(sessionStorage.getItem('landmade-about-prefetch'));
    if (entry && Date.now() - entry.time < 60000) {
      renderAboutContent(entry.content);
      warmed = entry.content;
    }
  } catch {}
  try {
    const content = await read('/api/about');
    if (JSON.stringify(content) !== JSON.stringify(warmed)) renderAboutContent(content);
  } catch {
    if (!warmed) renderAboutContent(await read('content.json'));
  }
}
loadAboutContent().catch(error => console.warn('关于我们文案加载失败。',error));

const canvas = document.querySelector('#character');
const artwork = canvas.parentElement;
const poster = artwork.querySelector('.poster');
const sunriseLine = 631; // The green marker mapped to the original artwork.
const clamp = value => Math.max(-1, Math.min(1, value));
let pointer = null;
let updateAim = () => {};
about.addEventListener('pointermove', event => {
  if (event.pointerType === 'touch' || motion.matches) return;
  pointer = {x:event.clientX,y:event.clientY};
  updateAim();
}, {passive:true});
function clearAim() {
  pointer = null;
  updateAim();
}
about.addEventListener('pointerleave', clearAim);
window.addEventListener('blur', clearAim);

async function setupCharacter() {
  if (motion.matches || !matchMedia('(any-hover: hover)').matches) return;
  const context = canvas.getContext('2d', {alpha:true});
  const artWidth = canvas.width;
  const artHeight = canvas.height;
  const response = await fetch('assets/gaze60/sequence.json?v=2');
  if (!context || !response.ok) return;
  const {width,height,spriteWidth,spriteHeight,columns,rows,points,bounds,starter} = await response.json();
  const slots = columns * rows;
  const sheetCount = Math.ceil(points.length / slots);
  const sheets = new Array(sheetCount);
  async function loadSheet(name) {
    const sheet = new Image();
    sheet.src = 'assets/gaze60/' + name + '.webp?v=2';
    await sheet.decode();
    return sheet;
  }
  const starterSheet = await loadSheet('starter');
  const starterSlots = new Map(starter.map((index,slot) => [index,slot]));

  const [bodyLeft,bodyTop,bodyWidth,bodyHeight] = bounds;
  const scale = 540 / bodyHeight;
  // Align the neutral helmet and shoulders to the original 1672 × 941 layout.
  const artLeft = 1242 - (bodyLeft + bodyWidth/2) * scale;
  const artTop = 401 - bodyTop * scale;
  const tileCanvas = document.createElement('canvas');
  tileCanvas.width = spriteWidth;
  tileCanvas.height = spriteHeight;
  const tileContext = tileCanvas.getContext('2d');
  let shown = -1;
  let shownDetail = null;
  let detailTimer = 0;
  const details = new Map();
  function paint() {
    context.clearRect(0,0,canvas.width,canvas.height);
    context.drawImage(shownDetail || tileCanvas,0,0,canvas.width,canvas.height);
  }
  async function showDetail(index) {
    if (index !== shown || motion.matches) return;
    let detail = details.get(index);
    if (!detail) {
      detail = new Image();
      detail.src = 'assets/gaze60/detail/' + index + '.webp?v=2';
      try { await detail.decode(); }
      catch { return; }
      if (index !== shown || motion.matches) return;
      if (details.size >= 6) details.delete(details.keys().next().value);
      details.set(index, detail);
    }
    shownDetail = detail;
    paint();
  }
  function show(index) {
    if (shown === index) return;
    shown = index;
    shownDetail = details.get(index) || null;
    const fullSheet = sheets[Math.floor(index/slots)];
    const slot = fullSheet ? index % slots : starterSlots.get(index);
    tileContext.clearRect(0,0,spriteWidth,spriteHeight);
    tileContext.drawImage(fullSheet || starterSheet,(slot%columns)*spriteWidth,Math.floor(slot/columns)*spriteHeight,spriteWidth,spriteHeight,0,0,spriteWidth,spriteHeight);
    paint();
    // Keep the motion sprites responsive and load more detail only for a held pose.
    clearTimeout(detailTimer);
    if (!shownDetail) detailTimer = setTimeout(() => showDetail(index), 230);
  }

  const [originX,originY] = points[0];
  const horizontal = Math.max(1, ...points.map(([x]) => Math.abs(x-originX)));
  const vertical = Math.max(1, ...points.map(([,y]) => Math.abs(y-originY)));
  const poses = points.map(([x,y]) => [(x-originX)/horizontal, (y-originY)/vertical]);
  let aimX = 0, aimY = 0, targetX = 0, targetY = 0, frame = 0, last = 0;

  function poseAt(x,y) {
    // The rightward samples have a wider gap near the center. Cross that gap
    // earlier on a horizontal sweep instead of lingering on the frontal cluster.
    if (x > 0) {
      const level = Math.max(0,1-Math.abs(y)/.27);
      const nearby = Math.min(1,x/.18);
      x += (1-x)*.39*level*nearby;
    }
    const xWeight = 1 + 2 * Math.abs(y) * Math.max(0,1-Math.abs(x)*3);
    const yWeight = 1.18 + 1.8 * Math.abs(x) * Math.max(0,1-Math.abs(y)*3);
    let nearest=0, best=Infinity;
    for (let i=1; i<poses.length; i++) {
      if (!sheets[Math.floor(i/slots)] && !starterSlots.has(i)) continue;
      const [px,py] = poses[i];
      const error = (x-px)**2 * xWeight + (y-py)**2 * yWeight;
      if (error < best) { nearest=i;best=error; }
    }
    if (shown <= 0) return nearest;
    const [currentX,currentY] = poses[shown];
    const current = (x-currentX)**2 * xWeight + (y-currentY)**2 * yWeight;
    return current <= best+.0014 ? shown : nearest;
  }
  function tick(now) {
    frame=0;
    const dt=last ? Math.min(40,now-last) : 16;
    const factor=1-Math.exp(-dt/65);
    aimX += (targetX-aimX)*factor;
    aimY += (targetY-aimY)*factor;
    const moving = Math.abs(targetX-aimX)+Math.abs(targetY-aimY) > .006;
    if (moving) {
      last=now;
      frame=requestAnimationFrame(tick);
    } else {
      aimX=targetX;
      aimY=targetY;
      last=0;
    }
    // Match the current direction in screen space. The order of frames in the source
    // video must not drive the path when the pointer reverses or crosses the center.
    show(!pointer && !moving ? 0 : poseAt(aimX,aimY));
  }
  let characterX, characterY, reachX, reachY, sunriseY, sunriseReach;
  let layoutWidth,layoutHeight,lastLight;
  function measure() {
    const rect=artwork.getBoundingClientRect();
    const zoom=Math.max(rect.width/artWidth,rect.height/artHeight);
    const positionX=parseFloat(getComputedStyle(poster).objectPosition)/100;
    const artX=(rect.width-artWidth*zoom)*(Number.isFinite(positionX)?positionX:1);
    const artY=rect.height-artHeight*zoom;
    if (layoutWidth!==rect.width || layoutHeight!==rect.height) {
      layoutWidth=rect.width;
      layoutHeight=rect.height;
      canvas.style.left=(artX+artLeft*zoom)+'px';
      canvas.style.top=(artY+artTop*zoom)+'px';
      canvas.style.width=width*scale*zoom+'px';
      canvas.style.height=height*scale*zoom+'px';
    }
    const pixelRatio=Math.min(2,Math.max(1,Math.ceil(zoom*(window.devicePixelRatio || 1)*4)/4));
    const canvasWidth=Math.round(width*scale*pixelRatio);
    const canvasHeight=Math.round(height*scale*pixelRatio);
    if (canvas.width!==canvasWidth || canvas.height!==canvasHeight) {
      canvas.width=canvasWidth;
      canvas.height=canvasHeight;
      paint();
    }
    characterX=rect.left+artX+(artLeft+originX*scale)*zoom;
    characterY=rect.top+artY+(artTop+originY*scale)*zoom;
    reachX=Math.max(155,280*zoom);
    reachY=Math.max(120,220*zoom);
    sunriseY=rect.bottom-(artHeight-sunriseLine)*zoom;
    sunriseReach=Math.max(1,sunriseY-(characterY-reachY));
    updateAim();
  }
  updateAim = () => {
    targetX = pointer ? clamp((pointer.x-characterX)/reachX) : 0;
    targetY = pointer ? clamp((pointer.y-characterY)/reachY) : 0;
    const light = pointer ? Math.max(0,clamp((sunriseY-pointer.y)/sunriseReach)).toFixed(3) : '0';
    if (lastLight!==light) {
      lastLight=light;
      artwork.style.setProperty('--earth-light',light);
    }
    if (!frame && (targetX!==aimX || targetY!==aimY || (!pointer && shown!==0))) frame=requestAnimationFrame(tick);
  };
  window.addEventListener('resize',measure,{passive:true});
  window.addEventListener('scroll',measure,{passive:true});
  new ResizeObserver(measure).observe(artwork);
  motion.addEventListener('change', () => {
    if (motion.matches) { about.removeAttribute('data-motion');clearAim(); }
    else {
      about.dataset.motion='ready';
      measure();
      if (!shownDetail) showDetail(shown);
    }
  });
  show(0);
  if (!motion.matches) about.dataset.motion='ready';
  measure();

  async function loadRemainingSheets() {
    // Give the starter sheet time to paint, then decode the other poses in small groups.
    for (let first=0; first<sheetCount; first+=3) {
      await Promise.allSettled(Array.from({length:Math.min(3,sheetCount-first)},async (_,offset) => {
        const index=first+offset;
        sheets[index]=await loadSheet('view-' + index);
      }));
      if (pointer && !frame && !motion.matches) frame=requestAnimationFrame(tick);
    }
  }
  if ('requestIdleCallback' in window) window.requestIdleCallback(loadRemainingSheets,{timeout:300});
  else setTimeout(loadRemainingSheets,80);
}
setupCharacter().catch(error => console.warn('角色动效初始化失败，已显示静态画面。',error));
