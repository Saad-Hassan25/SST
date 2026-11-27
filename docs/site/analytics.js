/* Google Tag Manager for every public Prompter page.
   GA4 (and any other tags) are configured inside the container in Tag Manager.
   To switch containers, change the ID below; set it to '' to load nothing. */
(function () {
  const GTM_ID = 'GTM-TL2M64VM';

  if (!GTM_ID || !/^GTM-[A-Z0-9]+$/i.test(GTM_ID)) return;
  window.dataLayer = window.dataLayer || [];
  window.dataLayer.push({ 'gtm.start': new Date().getTime(), event: 'gtm.js' });
  const script = document.createElement('script');
  script.async = true;
  script.src = 'https://www.googletagmanager.com/gtm.js?id=' + encodeURIComponent(GTM_ID);
  document.head.appendChild(script);
})();
