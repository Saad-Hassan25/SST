/* Google Analytics 4 for every public Prompter page.
   The Measurement ID below comes from GA4 (Admin > Data streams). Set it to ''
   to load nothing. */
(function () {
  const GA_MEASUREMENT_ID = 'G-QXK5FYFLHM';

  if (location.origin !== 'https://prompter.neuralforge.tech') return;
  if (!GA_MEASUREMENT_ID || !/^G-[A-Z0-9]+$/i.test(GA_MEASUREMENT_ID)) return;
  window.dataLayer = window.dataLayer || [];
  window.gtag = function () { window.dataLayer.push(arguments); };
  window.gtag('js', new Date());
  // Result links carry private job IDs in the query string (?job=, ?media_job=),
  // so only the page path is reported.
  window.gtag('config', GA_MEASUREMENT_ID, { page_location: location.origin + location.pathname,
    page_referrer: document.referrer.split(/[?#]/)[0] });
  const script = document.createElement('script');
  script.async = true;
  script.src = 'https://www.googletagmanager.com/gtag/js?id=' + encodeURIComponent(GA_MEASUREMENT_ID);
  document.head.appendChild(script);
})();
