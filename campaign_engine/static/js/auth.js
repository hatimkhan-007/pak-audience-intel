/* Auth-page behaviour: show/hide password, confirm-password check, loading state. Loaded as an external file (CSP). */
document.addEventListener('DOMContentLoaded', function () {
  document.querySelectorAll('[data-toggle-password]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var input = btn.parentElement.querySelector('input');
      var show = input.type === 'password';
      input.type = show ? 'text' : 'password';
      btn.textContent = show ? 'Hide' : 'Show';
      btn.setAttribute('aria-label', show ? 'Hide password' : 'Show password');
    });
  });
  document.querySelectorAll('form[data-loading-form]').forEach(function (form) {
    form.addEventListener('submit', function (event) {
      var pw = form.querySelector('input[name=password]');
      var confirm = form.querySelector('input[name=confirm_password]');
      if (confirm && pw && pw.value !== confirm.value) {
        event.preventDefault();
        confirm.setCustomValidity('The passwords do not match.');
        confirm.reportValidity();
        confirm.addEventListener('input', function () { confirm.setCustomValidity(''); }, { once: true });
        return;
      }
      var button = form.querySelector('button[type=submit]');
      if (button) { button.disabled = true; button.querySelector('.label').textContent = 'Please wait…'; }
    });
  });
});
