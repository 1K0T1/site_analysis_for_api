document.querySelector(".grid_register").addEventListener("submit", (e) => {
    const { username, password1, password2, email } = e.target;

    const hasSpace = /\s/;
    const invalidUsername = /[^a-zA-Z0-9_]/;

    if (
        hasSpace.test(username.value) ||
        hasSpace.test(password1.value) ||
        hasSpace.test(password2.value) ||
        hasSpace.test(email.value) ||
        invalidUsername.test(username.value)
    ) {
        e.preventDefault();
        alert("❗ Данные введены неверно.\nУберите пробелы и недопустимые символы.");
        return;
    }

    if (password1.value !== password2.value) {
        e.preventDefault();
        alert("❗ Пароли не совпадают.");
    }
});