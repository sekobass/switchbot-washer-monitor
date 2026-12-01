const canvas = document.querySelector("#current-chart");
const chartData = document.querySelector("#chart-data");

if (canvas && chartData) {
  const { series, maxGap } = JSON.parse(chartData.textContent);
  const start = Date.parse(series[0][0]);
  const points = series.map(([date, amps]) => ([(Date.parse(date) - start) / 60000, amps]));
  const maxMinutes = Math.max(4, Math.ceil(points[points.length - 1][0] / 4) * 4);
  const maxAmps = points.reduce((peak, [, amps]) => Math.max(peak, amps ?? 0), 0.5);

  function draw() {
    const width = canvas.clientWidth;
    const height = canvas.clientHeight;
    const ratio = window.devicePixelRatio || 1;
    canvas.width = width * ratio;
    canvas.height = height * ratio;
    const ctx = canvas.getContext("2d");
    ctx.scale(ratio, ratio);
    ctx.font = "12px system-ui";
    ctx.fillStyle = "#456069";
    const left = Math.max(46, Math.ceil(ctx.measureText(maxAmps.toFixed(2)).width) + 12);
    const top = 22;
    const bottom = height - 32;
    const plotWidth = width - left - 30;
    const x = (minutes) => left + minutes / maxMinutes * plotWidth;
    const y = (amps) => bottom - amps / maxAmps * (bottom - top);

    ctx.fillText("A", 5, 13);
    ctx.strokeStyle = "#dce9e7";
    for (let step = 0; step <= 4; step += 1) {
      const amps = maxAmps * step / 4;
      ctx.fillText(amps.toFixed(2), 5, y(amps) + 4);
      ctx.beginPath();
      ctx.moveTo(left, y(amps));
      ctx.lineTo(left + plotWidth, y(amps));
      ctx.stroke();
      ctx.fillText(`${maxMinutes * step / 4}`, x(maxMinutes * step / 4) - 6, bottom + 18);
    }
    ctx.fillText("分", width - 15, bottom + 18);

    ctx.strokeStyle = "#167562";
    ctx.fillStyle = "#167562";
    ctx.lineWidth = 2;
    ctx.beginPath();
    let previous = null;
    for (const [minutes, amps] of points) {
      if (amps === null) {
        previous = null;
        continue;
      }
      if (previous === null || (minutes - previous) * 60 > maxGap) {
        ctx.moveTo(x(minutes), y(amps));
      } else {
        ctx.lineTo(x(minutes), y(amps));
      }
      previous = minutes;
    }
    ctx.stroke();
    for (const [minutes, amps] of points) {
      if (amps !== null) ctx.fillRect(x(minutes) - 1.5, y(amps) - 1.5, 3, 3);
    }
  }

  new ResizeObserver(draw).observe(canvas);
  draw();
}
