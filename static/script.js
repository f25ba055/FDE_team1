// script.js — 画面操作の補助だけ(業務ルールはここに書かない。app.py に書く)

// data-autosubmit を付けた選択欄は、選び直したらすぐフォームを送信する(部署切り替え)
document.querySelectorAll('[data-autosubmit]').forEach(element => {
    element.addEventListener('change', () => element.form.submit());
});

// data-print を付けたボタンは、ブラウザの印刷画面を開く(作業指示書・台帳)
document.querySelectorAll('[data-print]').forEach(button => {
    button.addEventListener('click', () => window.print());
});

// data-confirm を付けたボタンは、送信前に確認する(差し戻しなど)
document.querySelectorAll('[data-confirm]').forEach(button => {
    button.addEventListener('click', event => {
        if (!confirm(button.dataset.confirm)) {
            event.preventDefault();
        }
    });
});
