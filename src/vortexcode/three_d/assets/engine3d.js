/* VortexCode 3D — tiny dependency-free WebGL game runtime. */
(function () {
  "use strict";

  var scene = window.GAME3D_SCENE || {};
  var meta = window.GAME3D_META || {};
  var canvas = document.getElementById("game-canvas");
  var hudTitle = document.getElementById("hud-title");
  var hudGoal = document.getElementById("hud-goal");
  var hudScore = document.getElementById("hud-score");
  var hudTime = document.getElementById("hud-time");
  var hudHealth = document.getElementById("hud-health");
  var hudAmmo = document.getElementById("hud-ammo");
  var hudEnemies = document.getElementById("hud-enemies");
  var hudControls = document.getElementById("hud-controls");
  var crosshair = document.getElementById("crosshair");
  var damageVignette = document.getElementById("damage-vignette");
  var weaponView = document.getElementById("weapon-view");
  var weaponAmmo = document.getElementById("weapon-ammo");
  var overlay = document.getElementById("overlay");
  var overlayTitle = document.getElementById("overlay-title");
  var overlayText = document.getElementById("overlay-text");
  var restartBtn = document.getElementById("restart-btn");
  var restartHudBtn = document.getElementById("restart-hud-btn");
  var objectiveType = scene.goal || "collect";
  var shooter = objectiveType === "shooter";

  if (!canvas) return;
  if (hudTitle) hudTitle.textContent = meta.name || scene.title || "3D-игра";
  if (hudGoal) hudGoal.textContent = scene.goal_text || "Цель: исследуй сцену";
  if ((scene.camera_mode === "first" || shooter) && document.body) {
    document.body.classList.add("first-person");
    if (shooter) document.body.classList.add("shooter");
  }
  if (hudControls) {
    hudControls.textContent = shooter
      ? "WASD — движение · мышь — обзор · ЛКМ — огонь · R — перезарядка · Space — прыжок · T — заново"
      : "WASD / стрелки — движение · мышь (зажми) — обзор · Space — прыжок · R — заново";
  }
  if (restartHudBtn && shooter) restartHudBtn.textContent = "↻ Раунд заново (T)";

  var gl = canvas.getContext("webgl") || canvas.getContext("experimental-webgl");
  if (!gl) {
    if (overlay) overlay.classList.remove("hidden");
    if (overlayTitle) overlayTitle.textContent = "WebGL недоступен";
    if (overlayText) overlayText.textContent = "Открой игру в браузере с поддержкой WebGL.";
    return;
  }

  // ---------------------------------------------------------------- math
  function identity() {
    return [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1];
  }
  function multiply(a, b) {
    var out = new Array(16);
    for (var col = 0; col < 4; col++) {
      for (var row = 0; row < 4; row++) {
        out[col * 4 + row] =
          a[0 * 4 + row] * b[col * 4 + 0] +
          a[1 * 4 + row] * b[col * 4 + 1] +
          a[2 * 4 + row] * b[col * 4 + 2] +
          a[3 * 4 + row] * b[col * 4 + 3];
      }
    }
    return out;
  }
  function perspective(fovy, aspect, near, far) {
    var f = 1.0 / Math.tan(fovy / 2);
    var nf = 1.0 / (near - far);
    return [
      f / aspect, 0, 0, 0,
      0, f, 0, 0,
      0, 0, (far + near) * nf, -1,
      0, 0, 2 * far * near * nf, 0
    ];
  }
  function lookAt(eye, center, up) {
    var zx = eye[0] - center[0], zy = eye[1] - center[1], zz = eye[2] - center[2];
    var zl = Math.hypot(zx, zy, zz) || 1;
    zx /= zl; zy /= zl; zz /= zl;
    var xx = up[1] * zz - up[2] * zy;
    var xy = up[2] * zx - up[0] * zz;
    var xz = up[0] * zy - up[1] * zx;
    var xl = Math.hypot(xx, xy, xz) || 1;
    xx /= xl; xy /= xl; xz /= xl;
    var yx = zy * xz - zz * xy;
    var yy = zz * xx - zx * xz;
    var yz = zx * xy - zy * xx;
    return [
      xx, yx, zx, 0,
      xy, yy, zy, 0,
      xz, yz, zz, 0,
      -(xx * eye[0] + xy * eye[1] + xz * eye[2]),
      -(yx * eye[0] + yy * eye[1] + yz * eye[2]),
      -(zx * eye[0] + zy * eye[1] + zz * eye[2]),
      1
    ];
  }
  function translation(x, y, z) {
    return [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, x, y, z, 1];
  }
  function scaling(x, y, z) {
    return [x, 0, 0, 0, 0, y, 0, 0, 0, 0, z, 0, 0, 0, 0, 1];
  }
  function rotationY(radians) {
    var c = Math.cos(radians), s = Math.sin(radians);
    return [c, 0, -s, 0, 0, 1, 0, 0, s, 0, c, 0, 0, 0, 0, 1];
  }
  function modelMatrix(obj, elapsed) {
    var p = obj.position || [0, 0, 0];
    var sc = obj.scale || [1, 1, 1];
    var deg = (obj.rotation_y || 0) + (obj.spin || 0) * elapsed;
    return multiply(multiply(translation(p[0], p[1], p[2]), rotationY(deg * Math.PI / 180)), scaling(sc[0], sc[1], sc[2]));
  }
  function hexToRgb(hex) {
    var clean = String(hex || "#ffffff").replace("#", "");
    if (clean.length === 3) clean = clean.split("").map(function (c) { return c + c; }).join("");
    var num = parseInt(clean, 16);
    if (isNaN(num)) return [0.7, 0.7, 0.9];
    return [((num >> 16) & 255) / 255, ((num >> 8) & 255) / 255, (num & 255) / 255];
  }

  // ---------------------------------------------------------------- meshes
  function buildTriangles(triangles) {
    var positions = [], normals = [];
    for (var i = 0; i < triangles.length; i++) {
      var a = triangles[i][0], b = triangles[i][1], c = triangles[i][2];
      var ux = b[0] - a[0], uy = b[1] - a[1], uz = b[2] - a[2];
      var vx = c[0] - a[0], vy = c[1] - a[1], vz = c[2] - a[2];
      var nx = uy * vz - uz * vy, ny = uz * vx - ux * vz, nz = ux * vy - uy * vx;
      var len = Math.hypot(nx, ny, nz) || 1;
      nx /= len; ny /= len; nz /= len;
      [a, b, c].forEach(function (p) {
        positions.push(p[0], p[1], p[2]);
        normals.push(nx, ny, nz);
      });
    }
    return { positions: positions, normals: normals, count: positions.length / 3 };
  }

  function cubeMesh() {
    var t = [];
    function quad(a, b, c, d) { t.push([a, b, c]); t.push([a, c, d]); }
    var p = [
      [-1, -1, -1], [1, -1, -1], [1, 1, -1], [-1, 1, -1],
      [-1, -1, 1], [1, -1, 1], [1, 1, 1], [-1, 1, 1]
    ];
    quad(p[4], p[5], p[6], p[7]); // front +Z
    quad(p[1], p[0], p[3], p[2]); // back -Z
    quad(p[5], p[1], p[2], p[6]); // right +X
    quad(p[0], p[4], p[7], p[3]); // left -X
    quad(p[7], p[6], p[2], p[3]); // top +Y
    quad(p[0], p[1], p[5], p[4]); // bottom -Y
    return buildTriangles(t);
  }

  function sphereMesh(segments, rings) {
    var triangles = [];
    function point(ring, seg) {
      var theta = ring / rings * Math.PI;
      var phi = seg / segments * Math.PI * 2;
      return [Math.sin(theta) * Math.cos(phi), Math.cos(theta), Math.sin(theta) * Math.sin(phi)];
    }
    for (var r = 0; r < rings; r++) {
      for (var s = 0; s < segments; s++) {
        var a = point(r, s), b = point(r + 1, s), c = point(r + 1, s + 1), d = point(r, s + 1);
        if (r !== 0) triangles.push([a, b, d]);
        if (r !== rings - 1) triangles.push([b, c, d]);
      }
    }
    return buildTriangles(triangles);
  }

  function pyramidMesh() {
    var apex = [0, 1, 0];
    var b = [[-1, -1, -1], [1, -1, -1], [1, -1, 1], [-1, -1, 1]];
    return buildTriangles([
      [apex, b[0], b[1]], [apex, b[1], b[2]], [apex, b[2], b[3]], [apex, b[3], b[0]],
      [b[0], b[2], b[1]], [b[0], b[3], b[2]]
    ]);
  }

  function cylinderMesh(segments) {
    var triangles = [];
    var top = [], bottom = [];
    for (var s = 0; s < segments; s++) {
      var a = s / segments * Math.PI * 2, b = (s + 1) / segments * Math.PI * 2;
      var x1 = Math.cos(a), z1 = Math.sin(a), x2 = Math.cos(b), z2 = Math.sin(b);
      top.push([x1, 1, z1]); bottom.push([x1, -1, z1]);
      triangles.push([[x1, -1, z1], [x1, 1, z1], [x2, 1, z2]]);
      triangles.push([[x1, -1, z1], [x2, 1, z2], [x2, -1, z2]]);
    }
    var centerTop = [0, 1, 0], centerBottom = [0, -1, 0];
    for (var i = 0; i < segments; i++) {
      var j = (i + 1) % segments;
      triangles.push([centerTop, top[i], top[j]]);
      triangles.push([centerBottom, bottom[j], bottom[i]]);
    }
    return buildTriangles(triangles);
  }

  var meshesData = {
    box: cubeMesh(),
    sphere: sphereMesh(14, 10),
    pyramid: pyramidMesh(),
    cylinder: cylinderMesh(16)
  };

  // ---------------------------------------------------------------- webgl
  var VS = [
    "attribute vec3 aPosition;",
    "attribute vec3 aNormal;",
    "uniform mat4 uModel; uniform mat4 uView; uniform mat4 uProj;",
    "varying vec3 vNormal; varying vec3 vWorld;",
    "void main(){ vec4 world = uModel * vec4(aPosition, 1.0);",
    "vWorld = world.xyz; vNormal = mat3(uModel) * aNormal;",
    "gl_Position = uProj * uView * world; }"
  ].join("\n");
  var FS = [
    "precision mediump float;",
    "varying vec3 vNormal; varying vec3 vWorld;",
    "uniform vec3 uColor; uniform vec3 uLightDir; uniform float uAmbient; uniform vec3 uCamera;",
    "void main(){ vec3 n = normalize(vNormal);",
    "if (!gl_FrontFacing) n = -n;",
    "vec3 l = normalize(uLightDir);",
    "float diff = max(dot(n, l), 0.0);",
    "vec3 v = normalize(uCamera - vWorld);",
    "float rim = pow(1.0 - max(dot(n, v), 0.0), 2.0) * 0.16;",
    "vec3 col = uColor * (uAmbient + diff * 0.85) + vec3(rim);",
    "gl_FragColor = vec4(col, 1.0); }"
  ].join("\n");

  function compile(type, source) {
    var sh = gl.createShader(type);
    gl.shaderSource(sh, source);
    gl.compileShader(sh);
    if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
      throw new Error(gl.getShaderInfoLog(sh) || "shader compile error");
    }
    return sh;
  }
  var program = gl.createProgram();
  gl.attachShader(program, compile(gl.VERTEX_SHADER, VS));
  gl.attachShader(program, compile(gl.FRAGMENT_SHADER, FS));
  gl.linkProgram(program);
  if (!gl.getProgramParameter(program, gl.LINK_STATUS)) {
    throw new Error(gl.getProgramInfoLog(program) || "program link error");
  }
  gl.useProgram(program);

  var loc = {
    position: gl.getAttribLocation(program, "aPosition"),
    normal: gl.getAttribLocation(program, "aNormal"),
    model: gl.getUniformLocation(program, "uModel"),
    view: gl.getUniformLocation(program, "uView"),
    proj: gl.getUniformLocation(program, "uProj"),
    color: gl.getUniformLocation(program, "uColor"),
    light: gl.getUniformLocation(program, "uLightDir"),
    ambient: gl.getUniformLocation(program, "uAmbient"),
    camera: gl.getUniformLocation(program, "uCamera")
  };

  var gpuMeshes = {};
  Object.keys(meshesData).forEach(function (key) {
    var data = meshesData[key];
    var posBuf = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, posBuf);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(data.positions), gl.STATIC_DRAW);
    var normBuf = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, normBuf);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(data.normals), gl.STATIC_DRAW);
    gpuMeshes[key] = { pos: posBuf, norm: normBuf, count: data.count };
  });

  gl.enable(gl.DEPTH_TEST);
  gl.disable(gl.CULL_FACE);
  gl.clearColor.apply(gl, hexToRgb(scene.sky_color || "#1e1e2e").concat([1]));

  // ---------------------------------------------------------------- state
  var state = {
    elapsed: 0,
    won: false,
    lost: false,
    collected: {},
    health: Number(scene.player_health) || 100,
    ammo: Number(scene.magazine_size) || 30,
    kills: 0,
    reloading: false,
    reloadTimer: 0,
    lastShot: -10,
    hitMarker: 0,
    damageFlash: 0,
    player: {
      x: 0, y: 0, z: 0, vy: 0, onGround: true,
      height: 1.75, radius: 0.42
    },
    yaw: 0,
    pitch: -0.18,
    keys: {},
    dragging: false,
    lastX: 0,
    lastY: 0
  };

  var objects = (scene.objects || []).map(function (obj, index) {
    var copy = Object.assign({}, obj);
    copy.id = copy.id || ("obj_" + index);
    return copy;
  });
  var solidObjects = objects.filter(function (obj) {
    return obj.solid !== false && !obj.collectible && !obj.goal && !obj.enemy;
  });
  var collectibles = objects.filter(function (obj) { return obj.collectible; });
  var goalObjects = objects.filter(function (obj) { return obj.goal; });
  var enemyObjects = objects.filter(function (obj) { return obj.enemy; });
  var enemyStates = {};

  function resetEnemies() {
    enemyStates = {};
    enemyObjects.forEach(function (obj) {
      var pos = (obj.position || [0, 0.9, 0]).slice();
      enemyStates[obj.id] = {
        obj: obj,
        home: pos.slice(),
        pos: pos.slice(),
        hp: Number(scene.enemy_health) || 60,
        alive: true,
        respawn: 0,
        cooldown: 0.7 + Math.random() * 0.9,
        flash: 0,
        strafeDir: Math.random() < 0.5 ? 1 : -1,
        strafeTimer: 0.8 + Math.random() * 1.2
      };
    });
  }

  function resetGame() {
    var start = scene.player_start || [0, 0, 6];
    state.player.x = Number(start[0]) || 0;
    state.player.y = Number(start[1]) || 0;
    state.player.z = Number(start[2]) || 0;
    state.player.vy = 0;
    state.player.onGround = true;
    state.elapsed = 0;
    state.won = false;
    state.lost = false;
    state.collected = {};
    state.health = Number(scene.player_health) || 100;
    state.ammo = Number(scene.magazine_size) || 30;
    state.kills = 0;
    state.reloading = false;
    state.reloadTimer = 0;
    state.lastShot = -10;
    state.hitMarker = 0;
    state.damageFlash = 0;
    state.yaw = 0;
    state.pitch = (scene.camera_mode === "first") ? 0 : -0.18;
    state.keys = {};
    resetEnemies();
    if (overlay) overlay.classList.add("hidden");
    if (overlayTitle) overlayTitle.textContent = "Победа!";
    if (damageVignette) damageVignette.style.opacity = "0";
    if (crosshair) crosshair.classList.remove("hit");
    if (weaponView) weaponView.classList.remove("reloading", "firing");
    updateHud();
  }

  function scoreText() {
    if (shooter) {
      var target = Number(scene.kills_to_win) || 0;
      return target > 0 ? state.kills + "/" + target : String(state.kills);
    }
    if (collectibles.length) {
      return Object.keys(state.collected).length + "/" + collectibles.length;
    }
    return state.won ? "1/1" : "0/1";
  }

  function aliveEnemyCount() {
    var count = 0;
    Object.keys(enemyStates).forEach(function (id) {
      if (enemyStates[id].alive) count += 1;
    });
    return count;
  }

  function updateHud() {
    if (hudScore) hudScore.textContent = scoreText();
    if (hudTime) hudTime.textContent = state.elapsed.toFixed(1) + "s";
    if (shooter) {
      if (hudHealth) hudHealth.textContent = String(Math.max(0, Math.round(state.health)));
      if (hudAmmo) hudAmmo.textContent = state.reloading ? "…" : String(state.ammo);
      if (weaponAmmo) weaponAmmo.textContent = state.reloading ? "перезарядка…" : state.ammo + " / ∞";
      if (hudEnemies) hudEnemies.textContent = String(aliveEnemyCount());
      if (weaponView) weaponView.classList.toggle("reloading", !!state.reloading);
    }
  }

  function winGame() {
    if (state.won || state.lost) return;
    state.won = true;
    if (overlay) overlay.classList.remove("hidden");
    if (overlayTitle) overlayTitle.textContent = shooter ? "🎉 Раунд выигран!" : "🎉 Победа!";
    if (overlayText) {
      overlayText.textContent = "Время: " + state.elapsed.toFixed(1) + " с · Счёт: " + scoreText();
    }
    updateHud();
  }

  function loseGame() {
    if (state.won || state.lost) return;
    state.lost = true;
    if (overlay) overlay.classList.remove("hidden");
    if (overlayTitle) overlayTitle.textContent = "☠ Вы погибли";
    if (overlayText) {
      overlayText.textContent = "Время: " + state.elapsed.toFixed(1) + " с · Убито: " + state.kills;
    }
    updateHud();
  }

  // ---------------------------------------------------------------- collisions
  function overlapsXZ(x, z, radius, obj) {
    var p = obj.position || [0, 0, 0];
    var s = obj.scale || [1, 1, 1];
    var minX = p[0] - s[0] / 2, maxX = p[0] + s[0] / 2;
    var minZ = p[2] - s[2] / 2, maxZ = p[2] + s[2] / 2;
    var cx = Math.max(minX, Math.min(x, maxX));
    var cz = Math.max(minZ, Math.min(z, maxZ));
    var dx = x - cx, dz = z - cz;
    return dx * dx + dz * dz < radius * radius;
  }

  function hitsSolid(x, y, z) {
    var pl = state.player;
    for (var i = 0; i < solidObjects.length; i++) {
      var obj = solidObjects[i];
      var p = obj.position || [0, 0, 0];
      var s = obj.scale || [1, 1, 1];
      var minY = p[1] - s[1] / 2, maxY = p[1] + s[1] / 2;
      if (y + pl.height <= minY + 0.03 || y >= maxY - 0.03) continue;
      if (overlapsXZ(x, z, pl.radius, obj)) return true;
    }
    return false;
  }

  function entityHitsSolid(x, z, yBottom, height, radius) {
    for (var i = 0; i < solidObjects.length; i++) {
      var obj = solidObjects[i];
      var p = obj.position || [0, 0, 0];
      var s = obj.scale || [1, 1, 1];
      var minY = p[1] - s[1] / 2, maxY = p[1] + s[1] / 2;
      if (yBottom + height <= minY + 0.03 || yBottom >= maxY - 0.03) continue;
      if (overlapsXZ(x, z, radius, obj)) return true;
    }
    return false;
  }

  function supportTop(x, z, oldY, newY) {
    var best = null;
    var pl = state.player;
    for (var i = 0; i < solidObjects.length; i++) {
      var obj = solidObjects[i];
      var p = obj.position || [0, 0, 0];
      var s = obj.scale || [1, 1, 1];
      var top = p[1] + s[1] / 2;
      if (oldY < top - 0.4 || newY > top) continue;
      if (top > oldY + 0.4) continue;
      if (!overlapsXZ(x, z, pl.radius * 0.9, obj)) continue;
      if (best === null || top > best) best = top;
    }
    return best;
  }

  function updatePlayer(dt) {
    var pl = state.player;
    var keys = state.keys;
    var speed = Number(scene.player_speed) || 6;
    var forward = (keys.KeyW || keys.ArrowUp ? 1 : 0) - (keys.KeyS || keys.ArrowDown ? 1 : 0);
    var strafe = (keys.KeyD ? 1 : 0) - (keys.KeyA ? 1 : 0);
    var turn = (keys.ArrowLeft ? 1 : 0) - (keys.ArrowRight ? 1 : 0);
    state.yaw += turn * 2.2 * dt;

    var fx = -Math.sin(state.yaw), fz = -Math.cos(state.yaw);
    var rx = Math.cos(state.yaw), rz = -Math.sin(state.yaw);
    var mx = fx * forward + rx * strafe;
    var mz = fz * forward + rz * strafe;
    var mlen = Math.hypot(mx, mz);
    if (mlen > 0) { mx /= mlen; mz /= mlen; }
    var sprint = (keys.ShiftLeft || keys.ShiftRight) ? 1.45 : 1.0;
    var stepX = mx * speed * sprint * dt;
    var stepZ = mz * speed * sprint * dt;

    if (stepX !== 0 && !hitsSolid(pl.x + stepX, pl.y, pl.z)) pl.x += stepX;
    if (stepZ !== 0 && !hitsSolid(pl.x, pl.y, pl.z + stepZ)) pl.z += stepZ;

    var gravity = Number(scene.gravity) || 22;
    var jumpV = Number(scene.jump_velocity) || 8.5;
    if ((keys.Space || keys.KeyE) && pl.onGround) {
      pl.vy = jumpV;
      pl.onGround = false;
    }
    if (keys.Space) delete keys.Space;
    if (keys.KeyE) delete keys.KeyE;

    pl.vy -= gravity * dt;
    var oldY = pl.y;
    var newY = pl.y + pl.vy * dt;
    if (newY <= 0) {
      pl.y = 0;
      pl.vy = 0;
      pl.onGround = true;
    } else if (pl.vy <= 0) {
      var top = supportTop(pl.x, pl.z, oldY, newY);
      if (top !== null) {
        pl.y = top;
        pl.vy = 0;
        pl.onGround = true;
      } else {
        pl.y = newY;
        pl.onGround = false;
      }
    } else {
      var blocked = false;
      for (var i = 0; i < solidObjects.length; i++) {
        var obj = solidObjects[i];
        var p = obj.position || [0, 0, 0];
        var s = obj.scale || [1, 1, 1];
        var bottom = p[1] - s[1] / 2;
        if (overlapsXZ(pl.x, pl.z, pl.radius, obj) && oldY + pl.height <= bottom + 0.05 && newY + pl.height > bottom) {
          newY = bottom - pl.height;
          pl.vy = 0;
          blocked = true;
          break;
        }
      }
      pl.y = blocked ? newY : newY;
      pl.onGround = false;
    }
    if (pl.y < -25) resetGame();
    if (shooter) {
      updateShooter(dt);
      return;
    }

    // collectibles
    var centerY = pl.y + 0.95;
    for (var c = 0; c < collectibles.length; c++) {
      var item = collectibles[c];
      if (state.collected[item.id]) continue;
      var ip = item.position || [0, 0, 0];
      var dist = Math.hypot(pl.x - ip[0], centerY - ip[1], pl.z - ip[2]);
      var reach = 1.15 + Math.max.apply(null, item.scale || [1, 1, 1]) * 0.35;
      if (dist <= reach) {
        state.collected[item.id] = true;
        updateHud();
      }
    }
    if (objectiveType === "collect" && collectibles.length &&
        Object.keys(state.collected).length >= collectibles.length) {
      winGame();
    }
    if (objectiveType === "reach") {
      for (var g = 0; g < goalObjects.length; g++) {
        var goal = goalObjects[g];
        var gp = goal.position || [0, 0, 0];
        var gs = goal.scale || [1, 1, 1];
        var reachG = 0.8 + Math.max(gs[0], gs[2]) * 0.55;
        if (Math.hypot(pl.x - gp[0], centerY - gp[1], pl.z - gp[2]) <= reachG) {
          winGame();
          break;
        }
      }
    }
  }

  // ---------------------------------------------------------------- shooter (CS-style)
  var audioCtx = null;

  function ensureAudio() {
    try {
      var AudioCtor = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtor) return;
      if (!audioCtx) audioCtx = new AudioCtor();
      if (audioCtx.state === "suspended" && audioCtx.resume) audioCtx.resume();
    } catch (e) {
      audioCtx = null;
    }
  }

  function playTone(freq, duration, type, volume, sweepTo) {
    if (!audioCtx) return;
    try {
      var osc = audioCtx.createOscillator();
      var gain = audioCtx.createGain();
      osc.type = type || "square";
      osc.frequency.setValueAtTime(freq, audioCtx.currentTime);
      if (sweepTo) osc.frequency.exponentialRampToValueAtTime(sweepTo, audioCtx.currentTime + duration);
      gain.gain.setValueAtTime(volume || 0.08, audioCtx.currentTime);
      gain.gain.exponentialRampToValueAtTime(0.0001, audioCtx.currentTime + duration);
      osc.connect(gain);
      gain.connect(audioCtx.destination);
      osc.start();
      osc.stop(audioCtx.currentTime + duration);
    } catch (e) {}
  }

  function playShot() { playTone(180, 0.08, "sawtooth", 0.11, 55); }
  function playHit() { playTone(900, 0.05, "square", 0.06, 500); }
  function playEnemyShot() { playTone(120, 0.07, "triangle", 0.045, 55); }

  function viewDirection() {
    var cp = Math.cos(state.pitch);
    return [-Math.sin(state.yaw) * cp, Math.sin(state.pitch), -Math.cos(state.yaw) * cp];
  }

  function rayBox(origin, dir, minX, minY, minZ, maxX, maxY, maxZ, maxDist) {
    var tmin = 0;
    var tmax = maxDist || 200;
    var o = [origin[0], origin[1], origin[2]];
    var d = [dir[0], dir[1], dir[2]];
    var mins = [minX, minY, minZ];
    var maxs = [maxX, maxY, maxZ];
    for (var i = 0; i < 3; i++) {
      if (Math.abs(d[i]) < 1e-8) {
        if (o[i] < mins[i] || o[i] > maxs[i]) return null;
      } else {
        var inv = 1 / d[i];
        var t1 = (mins[i] - o[i]) * inv;
        var t2 = (maxs[i] - o[i]) * inv;
        if (t1 > t2) { var tmp = t1; t1 = t2; t2 = tmp; }
        if (t1 > tmin) tmin = t1;
        if (t2 < tmax) tmax = t2;
        if (tmin > tmax) return null;
      }
    }
    return tmin <= tmax ? tmin : null;
  }

  function raycastWalls(origin, dir, maxDist) {
    var best = maxDist || 120;
    for (var i = 0; i < solidObjects.length; i++) {
      var obj = solidObjects[i];
      var p = obj.position || [0, 0, 0];
      var s = obj.scale || [1, 1, 1];
      var t = rayBox(
        origin, dir,
        p[0] - s[0] / 2, p[1] - s[1] / 2, p[2] - s[2] / 2,
        p[0] + s[0] / 2, p[1] + s[1] / 2, p[2] + s[2] / 2,
        best
      );
      if (t !== null && t > 0.02 && t < best) best = t;
    }
    return best;
  }

  function wallBlocked(from, to) {
    var dx = to[0] - from[0], dy = to[1] - from[1], dz = to[2] - from[2];
    var dist = Math.hypot(dx, dy, dz) || 1;
    if (dist < 0.2) return false;
    var hit = raycastWalls(from, [dx / dist, dy / dist, dz / dist], dist);
    return hit < dist - 0.4;
  }

  function startReload() {
    if (!shooter || state.reloading || state.won || state.lost) return;
    state.reloading = true;
    state.reloadTimer = Number(scene.reload_time) || 1.4;
    updateHud();
  }

  function finishReload() {
    state.reloading = false;
    state.reloadTimer = 0;
    state.ammo = Number(scene.magazine_size) || 30;
    updateHud();
  }

  function shoot() {
    if (!shooter || state.won || state.lost || state.reloading) return;
    var pl = state.player;
    var cooldown = Number(scene.fire_cooldown) || 0.14;
    if (state.elapsed - state.lastShot < cooldown) return;
    if (state.ammo <= 0) {
      startReload();
      return;
    }
    var origin = [pl.x, pl.y + 1.55, pl.z];
    var dir = viewDirection();
    state.lastShot = state.elapsed;
    state.ammo -= 1;
    playShot();
    if (weaponView) {
      weaponView.classList.remove("firing");
      void weaponView.offsetWidth;
      weaponView.classList.add("firing");
    }
    var bestDist = raycastWalls(origin, dir, 140);
    var target = null;
    Object.keys(enemyStates).forEach(function (id) {
      var st = enemyStates[id];
      if (!st.alive) return;
      var t = rayBox(
        origin, dir,
        st.pos[0] - 0.42, st.pos[1] - 0.9, st.pos[2] - 0.42,
        st.pos[0] + 0.42, st.pos[1] + 0.9, st.pos[2] + 0.42,
        bestDist
      );
      if (t !== null && t < bestDist) {
        bestDist = t;
        target = st;
      }
    });
    if (target) {
      target.hp -= Number(scene.weapon_damage) || 34;
      target.flash = 0.14;
      state.hitMarker = 0.14;
      playHit();
      if (target.hp <= 0) {
        target.alive = false;
        target.respawn = 2.4;
        target.pos = target.home.slice();
        state.kills += 1;
        var goal = Number(scene.kills_to_win) || 0;
        if (goal > 0 && state.kills >= goal) {
          updateHud();
          winGame();
          return;
        }
      }
    }
    updateHud();
  }

  function updateEnemies(dt) {
    if (state.lost || state.won) return;
    var pl = state.player;
    Object.keys(enemyStates).forEach(function (id) {
      if (state.lost || state.won) return;
      var st = enemyStates[id];
      if (!st.alive) {
        st.respawn -= dt;
        if (st.respawn <= 0) {
          st.alive = true;
          st.hp = Number(scene.enemy_health) || 60;
          st.pos = st.home.slice();
          st.cooldown = 0.8 + Math.random() * 0.8;
          st.flash = 0;
        }
        return;
      }
      if (st.flash > 0) st.flash = Math.max(0, st.flash - dt);
      var dx = pl.x - st.pos[0], dz = pl.z - st.pos[2];
      var dist = Math.hypot(dx, dz);
      var speed = Number(scene.enemy_speed) || 2.4;
      if (dist > 4.8) {
        var nx = dx / (dist || 1), nz = dz / (dist || 1);
        st.strafeTimer -= dt;
        if (st.strafeTimer <= 0) {
          st.strafeDir = -st.strafeDir;
          st.strafeTimer = 1.0 + Math.random() * 1.5;
        }
        var mx = (nx + (-nz) * st.strafeDir * 0.35) * speed * dt;
        var mz = (nz + nx * st.strafeDir * 0.35) * speed * dt;
        if (!entityHitsSolid(st.pos[0] + mx, st.pos[2] + mz, 0, 1.8, 0.35)) {
          st.pos[0] += mx;
          st.pos[2] += mz;
        } else if (!entityHitsSolid(st.pos[0] + mx, st.pos[2], 0, 1.8, 0.35)) {
          st.pos[0] += mx;
        } else if (!entityHitsSolid(st.pos[0], st.pos[2] + mz, 0, 1.8, 0.35)) {
          st.pos[2] += mz;
        }
      }
      st.cooldown -= dt;
      if (st.cooldown <= 0 && dist < 30) {
        var eye = [st.pos[0], st.pos[1] + 0.45, st.pos[2]];
        var target = [pl.x, pl.y + 1.45, pl.z];
        if (!wallBlocked(eye, target)) {
          st.cooldown = 1.0 + Math.random() * 0.9;
          playEnemyShot();
          var hitChance = Math.max(0.12, Math.min(0.7, 0.58 - dist * 0.012));
          if (Math.random() < hitChance) {
            var damage = (Number(scene.enemy_damage) || 8) + Math.floor(Math.random() * 4);
            state.health -= damage;
            state.damageFlash = 0.35;
            if (state.health <= 0) {
              state.health = 0;
              updateHud();
              loseGame();
            }
          }
        } else {
          st.cooldown = 0.35;
        }
      }
      if (!state.lost && dist < 1.2 && dist > 0) {
        state.health -= 1.5 * dt;
        state.damageFlash = Math.max(state.damageFlash, 0.12);
        if (state.health <= 0) {
          state.health = 0;
          updateHud();
          loseGame();
        }
      }
    });
  }

  function updateShooter(dt) {
    if (state.reloading) {
      state.reloadTimer -= dt;
      if (state.reloadTimer <= 0) finishReload();
    }
    if (state.hitMarker > 0) state.hitMarker = Math.max(0, state.hitMarker - dt);
    if (state.damageFlash > 0) state.damageFlash = Math.max(0, state.damageFlash - dt);
    if (damageVignette) damageVignette.style.opacity = String(Math.min(1, state.damageFlash * 2.4));
    if (crosshair) crosshair.classList.toggle("hit", state.hitMarker > 0);
    if (!state.lost && !state.won) updateEnemies(dt);
  }

  // ---------------------------------------------------------------- rendering
  function drawObject(kind, model, color) {
    var mesh = gpuMeshes[kind] || gpuMeshes.box;
    gl.bindBuffer(gl.ARRAY_BUFFER, mesh.pos);
    gl.enableVertexAttribArray(loc.position);
    gl.vertexAttribPointer(loc.position, 3, gl.FLOAT, false, 0, 0);
    gl.bindBuffer(gl.ARRAY_BUFFER, mesh.norm);
    gl.enableVertexAttribArray(loc.normal);
    gl.vertexAttribPointer(loc.normal, 3, gl.FLOAT, false, 0, 0);
    gl.uniformMatrix4fv(loc.model, false, new Float32Array(model));
    gl.uniform3fv(loc.color, new Float32Array(color));
    gl.drawArrays(gl.TRIANGLES, 0, mesh.count);
  }

  function resize() {
    var dpr = Math.min(window.devicePixelRatio || 1, 2);
    var w = Math.max(1, Math.floor(window.innerWidth * dpr));
    var h = Math.max(1, Math.floor(window.innerHeight * dpr));
    if (canvas.width !== w || canvas.height !== h) {
      canvas.width = w;
      canvas.height = h;
    }
    gl.viewport(0, 0, canvas.width, canvas.height);
  }

  function render() {
    resize();
    gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
    gl.useProgram(program);

    var pl = state.player;
    var aspect = canvas.width / Math.max(1, canvas.height);
    var proj = perspective(65 * Math.PI / 180, aspect, 0.1, 250);
    var fx = -Math.sin(state.yaw) * Math.cos(state.pitch);
    var fy = Math.sin(state.pitch);
    var fz = -Math.cos(state.yaw) * Math.cos(state.pitch);
    var target = [pl.x, pl.y + 1.15, pl.z];
    var eye;
    if (scene.camera_mode === "first") {
      eye = [pl.x, pl.y + 1.55, pl.z];
    } else {
      var dist = 6.6;
      eye = [target[0] - fx * dist, target[1] - fy * dist, target[2] - fz * dist];
    }
    var view = lookAt(eye, [eye[0] + fx, eye[1] + fy, eye[2] + fz], [0, 1, 0]);
    gl.uniformMatrix4fv(loc.proj, false, new Float32Array(proj));
    gl.uniformMatrix4fv(loc.view, false, new Float32Array(view));
    gl.uniform3f(loc.light, 0.55, 0.95, 0.38);
    gl.uniform1f(loc.ambient, Number(scene.ambient) || 0.45);
    gl.uniform3fv(loc.camera, new Float32Array(eye));

    // ground
    drawObject("box", modelMatrix({ position: [0, -0.1, 0], scale: [90, 0.2, 90] }, 0), hexToRgb(scene.ground_color || "#313244"));

    for (var i = 0; i < objects.length; i++) {
      var obj = objects[i];
      if (shooter && obj.enemy) {
        var es = enemyStates[obj.id];
        if (!es || !es.alive) continue;
        var bodyColor = es.flash > 0 ? "#ffffff" : (obj.color || "#f38ba8");
        var enemyBody = {
          position: es.pos,
          scale: obj.scale || [0.8, 1.8, 0.6],
          rotation_y: 0,
          spin: 0
        };
        drawObject(obj.kind || "box", modelMatrix(enemyBody, state.elapsed), hexToRgb(bodyColor));
        var enemyHead = {
          position: [es.pos[0], es.pos[1] + 1.0, es.pos[2]],
          scale: [0.42, 0.42, 0.42],
          rotation_y: 0,
          spin: 0
        };
        drawObject("sphere", modelMatrix(enemyHead, state.elapsed), hexToRgb(es.flash > 0 ? "#ffffff" : "#f5c2e7"));
        continue;
      }
      if (obj.collectible && state.collected[obj.id]) continue;
      drawObject(obj.kind || "box", modelMatrix(obj, state.elapsed), hexToRgb(obj.color || "#89b4fa"));
    }
  }

  var lastTime = performance.now();
  function frame(now) {
    var dt = Math.min(0.05, Math.max(0, (now - lastTime) / 1000));
    lastTime = now;
    if (!state.won && !state.lost) {
      state.elapsed += dt;
      updatePlayer(dt);
      updateHud();
    }
    render();
    window.requestAnimationFrame(frame);
  }

  // ---------------------------------------------------------------- input
  window.addEventListener("keydown", function (event) {
    ensureAudio();
    if (["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Space"].indexOf(event.code) !== -1) {
      event.preventDefault();
    }
    if (event.code === "KeyR") {
      if (shooter) startReload();
      else resetGame();
      return;
    }
    if (shooter && event.code === "KeyT") {
      resetGame();
      return;
    }
    if (event.code === "Space" || event.code === "KeyE") {
      if (!state.keys.Space && !state.keys.KeyE) {
        state.keys.Space = true;
      }
      return;
    }
    state.keys[event.code] = true;
  });
  window.addEventListener("keyup", function (event) {
    delete state.keys[event.code];
  });
  window.addEventListener("blur", function () { state.keys = {}; state.dragging = false; });

  canvas.addEventListener("contextmenu", function (event) { event.preventDefault(); });
  canvas.addEventListener("pointerdown", function (event) {
    ensureAudio();
    if (shooter) {
      if (document.pointerLockElement !== canvas && canvas.requestPointerLock) {
        try { canvas.requestPointerLock(); } catch (e) {}
      }
      if (event.button === 0) shoot();
    }
    state.dragging = true;
    state.lastX = event.clientX;
    state.lastY = event.clientY;
    try { canvas.setPointerCapture(event.pointerId); } catch (e) {}
  });
  canvas.addEventListener("pointermove", function (event) {
    var dx = 0, dy = 0;
    if (document.pointerLockElement === canvas) {
      dx = event.movementX || 0;
      dy = event.movementY || 0;
    } else if (state.dragging) {
      dx = event.clientX - state.lastX;
      dy = event.clientY - state.lastY;
      state.lastX = event.clientX;
      state.lastY = event.clientY;
    } else {
      return;
    }
    state.yaw -= dx * 0.0045;
    state.pitch -= dy * 0.0035;
    state.pitch = Math.max(-1.15, Math.min(1.15, state.pitch));
  });
  canvas.addEventListener("pointerup", function (event) {
    state.dragging = false;
    try { canvas.releasePointerCapture(event.pointerId); } catch (e) {}
  });
  canvas.addEventListener("pointercancel", function () { state.dragging = false; });

  if (restartBtn) restartBtn.addEventListener("click", resetGame);
  if (restartHudBtn) restartHudBtn.addEventListener("click", resetGame);

  window.VORTEX3D = {
    scene: scene,
    state: state,
    restart: resetGame,
    win: winGame,
    shoot: shoot,
    reload: startReload,
    enemies: function () { return enemyStates; }
  };

  resetGame();
  updateHud();
  window.requestAnimationFrame(frame);
})();
