const BookfinderMark = (() => {
    const ink = '#242424';
    const turnDuration = 720;
    const idlePeriod = 3600;

    const original = [
        {x: 34.5, y: 55.1, rx: 25.9, ry: 26.4, tilt: 0},
        {x: 75.6, y: 55, rx: 7.4, ry: 8.6, tilt: 0},
        {x: 62.3, y: 71.9, rx: 2.65, ry: 2.05, tilt: -12}
    ];
    const reflect = mark => ({...mark, x: 100 - mark.x, tilt: -mark.tilt});
    const mirrored = [reflect(original[1]), reflect(original[0]), reflect(original[2])];
    const poses = {original, mirrored};
    const idleDrift = [{lift: 1.30, delay: 0}, {lift: 1.07, delay: 195}, {lift: .85, delay: 315}];
    const otherSide = face => face === 'original' ? 'mirrored' : 'original';
    const reduced = matchMedia('(prefers-reduced-motion: reduce)');
    const mix = (start, end, progress) => start + (end - start) * progress;
    const smooth = progress => progress * progress * (3 - 2 * progress);

    function spring(progress) {
        if (progress <= 0) return 0;
        if (progress >= 1) return 1;
        // 一次轻微回弹之后收敛到准确的镜像比例。
        const damping = 8.4;
        const frequency = 8.7;
        const decay = Math.exp(-damping * progress) *
            (Math.cos(frequency * progress) + damping / frequency * Math.sin(frequency * progress));
        return 1 - decay * (1 - smooth(Math.max(0, (progress - .76) / .24)));
    }

    function pulse(progress, start, end) {
        if (progress <= start || progress >= end) return 0;
        return Math.sin(Math.PI * (progress - start) / (end - start)) ** 2;
    }

    function pose(facing, progress, elapsed) {
        const eyes = spring(progress);
        const mouth = spring((progress - .065) / .935);
        const stretch = .065 * pulse(progress, .02, .40) - .026 * pulse(progress, .28, .63);
        const bounce = 1.2 * pulse(progress, .06, .46) - .32 * pulse(progress, .36, .70);
        const lifts = elapsed === null ? [0, 0, 0] : idleDrift.map(({lift, delay}) => {
            const phase = (elapsed - delay) * 2 * Math.PI / idlePeriod;
            return lift * (1 - Math.cos(phase)) / 2;
        });
        const largeEye = facing === 'original' ? 0 : 1;
        const target = poses[otherSide(facing)];
        const role = smooth(Math.min(eyes, 1));

        return poses[facing].map((mark, index) => {
            const destination = target[index];
            const isMouth = index === 2;
            const isLarge = index === largeEye;
            const travel = isMouth ? mouth : eyes;
            const squash = stretch * (isMouth ? -.32 : isLarge ? -.58 : 1);
            // 两个眼睛在换大小时逐渐交换浮动节奏，三个元素共用不断开的时间轴。
            const lift = isMouth ? lifts[2] : mix(lifts[isLarge ? 0 : 1], lifts[isLarge ? 1 : 0], role);

            return {
                x: mix(mark.x, destination.x, travel),
                y: mix(mark.y, destination.y, travel) - lift - bounce * (isMouth ? -.42 : .85),
                rx: mix(mark.rx, destination.rx, travel) * (1 - squash),
                ry: mix(mark.ry, destination.ry, travel) * (1 + squash),
                tilt: mix(mark.tilt, destination.tilt, travel)
            };
        });
    }

    function attach(canvas, {initial = 'original', animated = true} = {}) {
        const context = canvas.getContext('2d');
        if (!context) return {setFacing() {}};

        let width = 0;
        let height = 0;
        let facing = initial;
        let target = initial;
        let elapsed = 0;
        let turnStarted = null;
        let frame = null;
        let previousFrame = null;

        function canAnimate() {
            return animated && !reduced.matches && !document.hidden && width > 0 && height > 0;
        }

        function paint() {
            if (!width || !height) return;
            const side = Math.min(width, height);
            const scale = side / 100;
            const progress = turnStarted === null ? 0 : (elapsed - turnStarted) / turnDuration;
            const marks = pose(facing, progress, canAnimate() ? elapsed : null);
            context.setTransform(1, 0, 0, 1, 0, 0);
            context.clearRect(0, 0, width, height);
            context.setTransform(scale, 0, 0, scale, (width - side) / 2, (height - side) / 2 - 4.5 * scale);
            context.fillStyle = ink;
            for (const {x, y, rx, ry, tilt} of marks) {
                context.beginPath();
                context.ellipse(x, y, rx, ry, tilt * Math.PI / 180, 0, Math.PI * 2);
                context.fill();
            }
        }

        function tick(now) {
            if (previousFrame !== null) elapsed += Math.min(now - previousFrame, 48);
            previousFrame = now;
            if (turnStarted !== null && elapsed - turnStarted >= turnDuration) {
                facing = otherSide(facing);
                turnStarted = facing === target ? null : elapsed;
            }
            paint();
            frame = requestAnimationFrame(tick);
        }

        function syncFrame() {
            if (canAnimate()) {
                if (frame === null) frame = requestAnimationFrame(tick);
                return;
            }
            if (frame !== null) cancelAnimationFrame(frame);
            frame = null;
            previousFrame = null;
        }

        function settle() {
            facing = target;
            turnStarted = null;
        }

        function resize() {
            const pixelRatio = Math.min(devicePixelRatio || 1, 3);
            width = Math.round(canvas.clientWidth * pixelRatio);
            height = Math.round(canvas.clientHeight * pixelRatio);
            if (!width || !height) {
                settle();
            } else {
                if (canvas.width !== width) canvas.width = width;
                if (canvas.height !== height) canvas.height = height;
                paint();
            }
            syncFrame();
        }

        function setFacing(next) {
            if (next === target) return;
            target = next;
            if (!canAnimate()) {
                settle();
                paint();
            } else if (turnStarted === null) {
                turnStarted = elapsed;
            }
        }

        const observer = new ResizeObserver(resize);
        observer.observe(canvas);
        if (animated) {
            document.addEventListener('visibilitychange', syncFrame);
            reduced.addEventListener('change', () => {
                if (reduced.matches) settle();
                paint();
                syncFrame();
            });
        }
        resize();
        return {setFacing};
    }

    return {attach};
})();
