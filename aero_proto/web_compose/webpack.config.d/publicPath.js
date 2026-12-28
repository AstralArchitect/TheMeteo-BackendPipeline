// Explicit relative publicPath avoids Webpack 5's `Automatic publicPath is not supported in this browser`
// error in mobile WebViews / proxy preview environments where document.currentScript is unavailable.
config.output = config.output || {};
config.output.publicPath = "";
