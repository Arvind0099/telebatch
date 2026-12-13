/* The sign-in form of login.html. */
const form = document.getElementById('login'), error = document.getElementById('error');

form.addEventListener('submit', async e => {
  e.preventDefault();
  const button = form.querySelector('button');
  button.disabled = true;
  error.hidden = true;
  try {
    const res = await fetch('/login', {method: 'POST', body: new FormData(form), credentials: 'same-origin'});
    const data = await res.json();
    if (data.ok) { location.href = '/queue'; return; }
    throw new Error(data.error);
  } catch (err) {
    error.textContent = err.message || 'The server did not answer.';
    error.hidden = false;
    form.password.select();
  }
  button.disabled = false;
});
