/* Contact form: composes an email in the visitor's own mail app. Nothing is sent to a server. */
(function () {
  const form = document.getElementById('contact-form');
  if (!form) return;
  form.addEventListener('submit', function (event) {
    event.preventDefault();
    const value = (name) => (form.elements[name].value || '').trim();
    const topic = value('topic');
    const subject = '[Prompter] ' + topic + (value('subject') ? ': ' + value('subject') : '');
    const body = value('message') + '\n\n' + (value('name') ? 'Name: ' + value('name') + '\n' : '') +
      (value('email') ? 'Reply to: ' + value('email') + '\n' : '');
    const note = document.getElementById('contact-status');
    if (!value('message')) { note.textContent = 'Please write a message first.'; return; }
    window.location.href = 'mailto:' + form.dataset.to + '?subject=' + encodeURIComponent(subject) + '&body=' + encodeURIComponent(body);
    note.textContent = 'Your email app should open with the message ready to send. If nothing happens, email ' + form.dataset.to + ' directly.';
  });
})();
