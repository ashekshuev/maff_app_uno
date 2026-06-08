import sqlite3
import hashlib
import os
from datetime import datetime, timedelta
from contextlib import contextmanager
from typing import List, Optional

from fastapi import FastAPI, HTTPException, Depends, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse  # <-- Импортируем HTMLResponse
from pydantic import BaseModel
import uvicorn

# ========== Конфигурация ==========
SECRET_KEY = "your-super-secret-key-change-in-production"  # в продакшене замените
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24  # 1 день

# ---------- JWT хелперы (упрощённые, без внешних библиотек) ----------
import jwt

def create_access_token(data: dict):
    to_encode = data.copy()
    expire = datetime.utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt

def decode_token(token: str):
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        return payload
    except jwt.PyJWTError:
        return None

# ---------- База данных ----------
DB_NAME = "sport_mafia.db"

@contextmanager
def get_db():
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()

def init_db():
    with get_db() as conn:
        # Таблица игр
        conn.execute('''
            CREATE TABLE IF NOT EXISTS games (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                team1 TEXT NOT NULL,
                team2 TEXT NOT NULL,
                score1 INTEGER DEFAULT 0,
                score2 INTEGER DEFAULT 0,
                winner TEXT,  -- 'team1', 'team2', 'draw'
                played_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        # Таблица пользователей (один оператор)
        conn.execute('''
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT DEFAULT 'operator'
            )
        ''')
        # Создаём оператора по умолчанию (admin / admin)
        admin_hash = hashlib.sha256("admin".encode()).hexdigest()
        conn.execute(
            "INSERT OR IGNORE INTO users (username, password_hash, role) VALUES (?, ?, ?)",
            ("admin", admin_hash, "operator")
        )
        conn.commit()

# Вызываем инициализацию при старте
init_db()

# ---------- Pydantic модели ----------
class GameCreate(BaseModel):
    team1: str
    team2: str
    score1: int = 0
    score2: int = 0
    winner: Optional[str] = None

class GameUpdate(BaseModel):
    team1: Optional[str] = None
    team2: Optional[str] = None
    score1: Optional[int] = None
    score2: Optional[int] = None
    winner: Optional[str] = None

class GameResponse(BaseModel):
    id: int
    team1: str
    team2: str
    score1: int
    score2: int
    winner: str
    played_at: str

class LoginRequest(BaseModel):
    username: str
    password: str

class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"

# ---------- FastAPI приложение ----------
app = FastAPI(title="Спортивная мафия — статистика игр")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Security
security = HTTPBearer()

def get_current_operator(credentials: HTTPAuthorizationCredentials = Depends(security)):
    token = credentials.credentials
    payload = decode_token(token)
    if not payload or payload.get("role") != "operator":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Недостаточно прав. Требуется оператор.",
        )
    return payload

# ---------- API эндпоинты (публичные) ----------
@app.get("/games", response_model=List[GameResponse])
def get_all_games():
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM games ORDER BY played_at DESC").fetchall()
        return [dict(row) for row in rows]

@app.get("/stats")
def get_statistics():
    """Возвращает турнирную таблицу: все команды, игры, очки (победа=3, ничья=1)"""
    with get_db() as conn:
        games = conn.execute("SELECT * FROM games").fetchall()
        teams = {}
        for g in games:
            t1, t2 = g["team1"], g["team2"]
            for t in (t1, t2):
                if t not in teams:
                    teams[t] = {"wins": 0, "draws": 0, "losses": 0, "goals_for": 0, "goals_against": 0}
            # обновляем статистику
            if g["winner"] == "team1":
                teams[t1]["wins"] += 1
                teams[t2]["losses"] += 1
            elif g["winner"] == "team2":
                teams[t2]["wins"] += 1
                teams[t1]["losses"] += 1
            else:  # draw
                teams[t1]["draws"] += 1
                teams[t2]["draws"] += 1
            teams[t1]["goals_for"] += g["score1"]
            teams[t1]["goals_against"] += g["score2"]
            teams[t2]["goals_for"] += g["score2"]
            teams[t2]["goals_against"] += g["score1"]
        
        result = []
        for team, data in teams.items():
            points = data["wins"]*3 + data["draws"]*1
            goal_diff = data["goals_for"] - data["goals_against"]
            result.append({
                "team": team,
                "matches": data["wins"]+data["draws"]+data["losses"],
                "wins": data["wins"],
                "draws": data["draws"],
                "losses": data["losses"],
                "goals_for": data["goals_for"],
                "goals_against": data["goals_against"],
                "goal_diff": goal_diff,
                "points": points
            })
        # сортировка по очкам, потом по разности голов
        result.sort(key=lambda x: (x["points"], x["goal_diff"]), reverse=True)
        return result

# ---------- API для оператора (требуют авторизации) ----------
@app.post("/games", response_model=GameResponse)
def create_game(game: GameCreate, operator=Depends(get_current_operator)):
    # автоопределение победителя, если не указан
    winner = game.winner
    if not winner:
        if game.score1 > game.score2:
            winner = "team1"
        elif game.score2 > game.score1:
            winner = "team2"
        else:
            winner = "draw"
    with get_db() as conn:
        cursor = conn.execute(
            "INSERT INTO games (team1, team2, score1, score2, winner) VALUES (?, ?, ?, ?, ?)",
            (game.team1, game.team2, game.score1, game.score2, winner)
        )
        conn.commit()
        new_id = cursor.lastrowid
        row = conn.execute("SELECT * FROM games WHERE id = ?", (new_id,)).fetchone()
        return dict(row)

@app.put("/games/{game_id}", response_model=GameResponse)
def update_game(game_id: int, game: GameUpdate, operator=Depends(get_current_operator)):
    with get_db() as conn:
        # получаем текущую игру
        current = conn.execute("SELECT * FROM games WHERE id = ?", (game_id,)).fetchone()
        if not current:
            raise HTTPException(status_code=404, detail="Игра не найдена")
        
        # обновляем только переданные поля
        team1 = game.team1 if game.team1 is not None else current["team1"]
        team2 = game.team2 if game.team2 is not None else current["team2"]
        score1 = game.score1 if game.score1 is not None else current["score1"]
        score2 = game.score2 if game.score2 is not None else current["score2"]
        winner = game.winner if game.winner is not None else current["winner"]
        
        # пересчёт победителя, если изменился счёт и winner не указан явно
        if game.winner is None and (game.score1 is not None or game.score2 is not None):
            if score1 > score2:
                winner = "team1"
            elif score2 > score1:
                winner = "team2"
            else:
                winner = "draw"
        
        conn.execute(
            "UPDATE games SET team1=?, team2=?, score1=?, score2=?, winner=? WHERE id=?",
            (team1, team2, score1, score2, winner, game_id)
        )
        conn.commit()
        updated = conn.execute("SELECT * FROM games WHERE id = ?", (game_id,)).fetchone()
        return dict(updated)

@app.delete("/games/{game_id}")
def delete_game(game_id: int, operator=Depends(get_current_operator)):
    with get_db() as conn:
        conn.execute("DELETE FROM games WHERE id = ?", (game_id,))
        conn.commit()
        return {"ok": True}

@app.post("/auth/login", response_model=TokenResponse)
def login(login_data: LoginRequest):
    password_hash = hashlib.sha256(login_data.password.encode()).hexdigest()
    with get_db() as conn:
        user = conn.execute(
            "SELECT id, username, role FROM users WHERE username = ? AND password_hash = ?",
            (login_data.username, password_hash)
        ).fetchone()
        if not user:
            raise HTTPException(status_code=401, detail="Неверный логин или пароль")
        token = create_access_token(data={"sub": user["username"], "role": user["role"]})
        return {"access_token": token}

# ---------- ВСТРОЕННЫЙ ФРОНТЕНД (HTML/JS) ----------
@app.get("/", response_class=HTMLResponse)  # <-- Явно указываем, что возвращаем HTML
def frontend():
    return """
<!DOCTYPE html>
<html>
<head>
    <title>Спортивная мафия — статистика и управление играми</title>
    <meta charset="UTF-8">
    <style>
        * { box-sizing: border-box; font-family: system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif; }
        body { max-width: 1300px; margin: 0 auto; padding: 20px; background: #f5f7fb; }
        h1, h2 { color: #1e293b; }
        .flex { display: flex; gap: 20px; flex-wrap: wrap; }
        .card { background: white; border-radius: 20px; padding: 20px; box-shadow: 0 4px 12px rgba(0,0,0,0.05); margin-bottom: 30px; }
        table { width: 100%; border-collapse: collapse; margin-top: 10px; }
        th, td { padding: 10px; text-align: left; border-bottom: 1px solid #e2e8f0; }
        th { background-color: #f1f5f9; }
        button { background: #3b82f6; border: none; color: white; padding: 6px 12px; border-radius: 8px; cursor: pointer; margin: 2px; }
        button.danger { background: #ef4444; }
        button.warning { background: #f59e0b; }
        input, select { padding: 8px; border-radius: 8px; border: 1px solid #cbd5e1; margin: 4px; }
        .admin-panel { background: #eef2ff; border-left: 5px solid #3b82f6; }
        .login-form { background: white; padding: 20px; border-radius: 20px; margin-bottom: 20px; }
        .stats-table th, .games-table th { background: #334155; color: white; }
        .badge { background: #10b981; color: white; border-radius: 20px; padding: 2px 8px; font-size: 0.8rem; }
        @media (max-width: 700px) { .flex { flex-direction: column; } }
    </style>
</head>
<body>
    <h1>⚽ Спортивная мафия — статистика игр</h1>
    
    <div id="authSection" class="login-form">
        <div id="unauthBox">
            <h3>Вход для оператора</h3>
            <input type="text" id="loginUsername" placeholder="Логин" value="admin">
            <input type="password" id="loginPassword" placeholder="Пароль" value="admin">
            <button id="loginBtn">Войти</button>
        </div>
        <div id="authBox" style="display:none;">
            <p>✅ Вы вошли как <strong id="currentUser">оператор</strong> <button id="logoutBtn" class="warning">Выйти</button></p>
        </div>
    </div>

    <div class="flex">
        <div class="card" style="flex:1">
            <h2>📊 Турнирная таблица</h2>
            <div id="statsContainer">Загрузка...</div>
        </div>
        <div class="card" style="flex:2">
            <h2>📋 Список игр</h2>
            <div id="gamesContainer">Загрузка...</div>
        </div>
    </div>

    <div id="adminPanel" class="card admin-panel" style="display:none;">
        <h2>✏️ Панель оператора: добавить игру</h2>
        <div style="display:flex; flex-wrap:wrap; gap:10px; align-items:end;">
            <input type="text" id="team1" placeholder="Команда 1">
            <input type="text" id="team2" placeholder="Команда 2">
            <input type="number" id="score1" placeholder="Голы 1" value="0" style="width:80px">
            <input type="number" id="score2" placeholder="Голы 2" value="0" style="width:80px">
            <select id="winnerSelect">
                <option value="">Авто (по счёту)</option>
                <option value="team1">Победа Команды 1</option>
                <option value="team2">Победа Команды 2</option>
                <option value="draw">Ничья</option>
            </select>
            <button id="addGameBtn">➕ Добавить игру</button>
        </div>
        <p style="font-size:0.8rem; margin-top:10px;">* Чтобы редактировать или удалить игру, нажмите на неё в списке ниже.</p>
    </div>

    <script>
        let currentToken = localStorage.getItem('access_token');
        let isOperator = false;

        // Проверяем токен при загрузке
        function checkAuth() {
            if(currentToken) {
                document.getElementById('unauthBox').style.display = 'none';
                document.getElementById('authBox').style.display = 'block';
                document.getElementById('adminPanel').style.display = 'block';
                isOperator = true;
            } else {
                document.getElementById('unauthBox').style.display = 'block';
                document.getElementById('authBox').style.display = 'none';
                document.getElementById('adminPanel').style.display = 'none';
                isOperator = false;
            }
        }

        // Логин
        document.getElementById('loginBtn').onclick = async () => {
            const username = document.getElementById('loginUsername').value;
            const password = document.getElementById('loginPassword').value;
            const res = await fetch('/auth/login', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({username, password})
            });
            if(res.ok) {
                const data = await res.json();
                currentToken = data.access_token;
                localStorage.setItem('access_token', currentToken);
                checkAuth();
                loadAllData();
            } else {
                alert('Ошибка входа');
            }
        };

        // Логаут
        document.getElementById('logoutBtn').onclick = () => {
            localStorage.removeItem('access_token');
            currentToken = null;
            checkAuth();
            loadAllData();
        };

        // Загрузка статистики
        async function loadStats() {
            const res = await fetch('/stats');
            const stats = await res.json();
            if(!stats.length) {
                document.getElementById('statsContainer').innerHTML = '<p>Нет данных. Добавьте первую игру.</p>';
                return;
            }
            let html = '<table class="stats-table"><tr><th>Команда</th><th>И</th><th>В</th><th>Н</th><th>П</th><th>ЗГ</th><th>ПГ</th><th>±</th><th>О</th></tr>';
            stats.forEach(s => {
                html += `<tr>
                    <td><strong>${escapeHtml(s.team)}</strong></td>
                    <td>${s.matches}</td><td>${s.wins}</td><td>${s.draws}</td><td>${s.losses}</td>
                    <td>${s.goals_for}</td><td>${s.goals_against}</td><td>${s.goal_diff}</td>
                    <td><b>${s.points}</b></td>
                </tr>`;
            });
            html += '</table>';
            document.getElementById('statsContainer').innerHTML = html;
        }

        // Загрузка списка игр
        async function loadGames() {
            const res = await fetch('/games');
            const games = await res.json();
            if(!games.length) {
                document.getElementById('gamesContainer').innerHTML = '<p>Игр пока нет.</p>';
                return;
            }
            let html = '<table class="games-table"><tr><th>Дата</th><th>Команда 1</th><th>Счёт</th><th>Команда 2</th><th>Результат</th>';
            if(isOperator) html += '<th>Действия</th>';
            html += '</tr>';
            games.forEach(g => {
                const date = new Date(g.played_at).toLocaleString();
                let resultText = '';
                if(g.winner === 'team1') resultText = `${g.team1} победила`;
                else if(g.winner === 'team2') resultText = `${g.team2} победила`;
                else resultText = 'Ничья';
                html += `<tr>
                    <td>${date}</td>
                    <td>${escapeHtml(g.team1)}</td>
                    <td><b>${g.score1} : ${g.score2}</b></td>
                    <td>${escapeHtml(g.team2)}</td>
                    <td>${resultText}</td>`;
                if(isOperator) {
                    html += `<td>
                        <button class="warning" onclick="editGame(${g.id})">✏️</button>
                        <button class="danger" onclick="deleteGame(${g.id})">🗑️</button>
                    </td>`;
                }
                html += '</tr>';
            });
            html += '</table>';
            document.getElementById('gamesContainer').innerHTML = html;
        }

        // Добавление игры (только оператор)
        document.getElementById('addGameBtn').onclick = async () => {
            if(!isOperator) return alert('Требуется авторизация');
            const team1 = document.getElementById('team1').value.trim();
            const team2 = document.getElementById('team2').value.trim();
            if(!team1 || !team2) return alert('Введите названия команд');
            let score1 = parseInt(document.getElementById('score1').value) || 0;
            let score2 = parseInt(document.getElementById('score2').value) || 0;
            let winner = document.getElementById('winnerSelect').value;
            if(winner === '') winner = null;
            const res = await fetch('/games', {
                method: 'POST',
                headers: {'Content-Type': 'application/json', 'Authorization': `Bearer ${currentToken}`},
                body: JSON.stringify({team1, team2, score1, score2, winner})
            });
            if(res.ok) {
                // очистить форму
                document.getElementById('team1').value = '';
                document.getElementById('team2').value = '';
                document.getElementById('score1').value = '0';
                document.getElementById('score2').value = '0';
                document.getElementById('winnerSelect').value = '';
                loadAllData();
            } else {
                alert('Ошибка добавления');
            }
        };

        // Удаление игры
        window.deleteGame = async (id) => {
            if(!confirm('Удалить игру?')) return;
            const res = await fetch(`/games/${id}`, {method: 'DELETE', headers: {'Authorization': `Bearer ${currentToken}`}});
            if(res.ok) loadAllData();
            else alert('Ошибка удаления');
        };

        // Редактирование (простое: через prompt)
        window.editGame = async (id) => {
            if(!isOperator) return;
            // Получаем текущие данные (можно через GET /games/{id}, но у нас нет отдельного эндпоинта, перезапросим список)
            const res = await fetch('/games');
            const games = await res.json();
            const game = games.find(g => g.id === id);
            if(!game) return;
            const newTeam1 = prompt('Команда 1', game.team1);
            if(newTeam1 === null) return;
            const newTeam2 = prompt('Команда 2', game.team2);
            if(newTeam2 === null) return;
            let newScore1 = parseInt(prompt('Голы команды 1', game.score1));
            let newScore2 = parseInt(prompt('Голы команды 2', game.score2));
            if(isNaN(newScore1)) newScore1 = game.score1;
            if(isNaN(newScore2)) newScore2 = game.score2;
            let winnerChoice = prompt('Победитель (team1, team2, draw) или оставьте пустым для авто', game.winner);
            const updateData = {
                team1: newTeam1,
                team2: newTeam2,
                score1: newScore1,
                score2: newScore2,
                winner: winnerChoice ? winnerChoice : null
            };
            const updRes = await fetch(`/games/${id}`, {
                method: 'PUT',
                headers: {'Content-Type': 'application/json', 'Authorization': `Bearer ${currentToken}`},
                body: JSON.stringify(updateData)
            });
            if(updRes.ok) loadAllData();
            else alert('Ошибка обновления');
        };

        function loadAllData() {
            loadStats();
            loadGames();
        }

        function escapeHtml(str) {
            return str.replace(/[&<>]/g, function(m) {
                if(m === '&') return '&amp;';
                if(m === '<') return '&lt;';
                if(m === '>') return '&gt;';
                return m;
            });
        }

        checkAuth();
        loadAllData();
    </script>
</body>
</html>
    """