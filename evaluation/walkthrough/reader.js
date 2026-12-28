(() => {
  const links = [...document.querySelectorAll('a[href^="#L"]')];
  const clips = [...document.querySelectorAll('.clip')];
  const reader = document.querySelector('#reader');
  const back = reader.querySelector('.back');
  const mobile = window.matchMedia('(max-width: 940px)');
  let last = links[0];

  function show(link, jump) {
    const target = document.getElementById(link.hash.slice(1));
    if (!clips.includes(target)) return;
    if (link.matches('.lines')) last = link;
    else if (last.hash !== link.hash)
      last = links.find(item => item.matches('.lines') && item.hash === link.hash);
    back.hidden = false;
    for (const clip of clips) clip.hidden = clip !== target;
    for (const item of links) {
      if (item === link || item === last)
        item.setAttribute('aria-current', 'location');
      else item.removeAttribute('aria-current');
    }
    for (const item of document.querySelectorAll('ol li')) {
      item.classList.toggle('current', !!item.querySelector('[aria-current]'));
    }
    for (const row of target.querySelectorAll('[data-line]')) {
      const n = Number(row.dataset.line);
      row.classList.toggle('hot', n >= Number(link.dataset.start) && n <= Number(link.dataset.end));
    }
    const code = target.querySelector('.code');
    const line = code.querySelector('.hot');
    code.scrollTo(0, 0);
    if (line && line.getBoundingClientRect().bottom > code.getBoundingClientRect().bottom) {
      code.scrollTop = line.getBoundingClientRect().top - code.getBoundingClientRect().top - 32;
    }
    reader.scrollTop = 0;
    if (!jump) return;
    const top = reader.getBoundingClientRect().top;
    if (mobile.matches || top < 0 || top + target.offsetHeight > window.innerHeight) {
      reader.scrollIntoView({ block: 'start' });
    }
    reader.focus({ preventScroll: true });
  }
  for (const link of links) {
    link.addEventListener('click', event => {
      if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
      event.preventDefault();
      show(link, true);
    });
  }
  back.addEventListener('click', () => {
    last.scrollIntoView({ block: 'center' });
    last.focus({ preventScroll: true });
  });
  document.body.classList.add('active');
  show(links.find(link => link.hash === location.hash) || links[0], false);
})();
