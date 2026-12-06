const $ = girder.$;
const ItemView = girder.views.body.ItemView;
const { wrap } = girder.utilities.PluginUtils;

// meta.igsn holds one IGSN, a comma-separated list of them, or an array.
function igsnList(value) {
  const values = Array.isArray(value) ? value : String(value).split(',');
  return values.map((igsn) => String(igsn).trim()).filter((igsn) => igsn);
}

wrap(ItemView, 'render', function (render) {
  this.once('g:rendered', () => {
    const igsns = igsnList((this.model.get('meta') || {}).igsn || []);
    if (igsns.length) {
      const object = $('<div class="g-item-igsn g-info-list-entry"><i class="icon-barcode"></i></div>')
        .append(igsns.length > 1 ? ' IGSNs: ' : ' IGSN: ');
      igsns.forEach((igsn, index) => {
        if (index) {
          object.append(', ');
        }
        object.append($('<a>').attr('href', '#igsn/' + encodeURIComponent(igsn)).text(igsn));
      });
      this.$('.g-item-info').append(object);
    }
  });
  return render.call(this);
});
