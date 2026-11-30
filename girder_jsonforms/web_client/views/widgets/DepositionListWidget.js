import DepositionCollection from '../../collections/DepositionCollection';
import DepositionListWidgetTemplate from '../../templates/depositionListWidget.pug';
import '../../stylesheets/depositionListWidget.styl';
import DepositionListTemplate from '../../templates/depositionCheckboxList.pug';
import LinkEntryToDepositionWidget from './LinkEntryToDepositionWidget';

const PaginateWidget = girder.views.widgets.PaginateWidget;
const View = girder.views.View;
const router = girder.router;
const { defineFlags, formatDate, DATE_SECOND } = girder.misc;
const eventStream = girder.utilities.eventStream;
const { getCurrentUser } = girder.auth;
const { restRequest } = girder.rest;
const { SORT_ASC, SORT_DESC } = girder.constants;

const { _, $ } = girder;

// How many children an expanded deposition loads at a time. Batches of a few
// hundred are common, so they are paged too rather than dumped at once.
const CHILD_PAGE_SIZE = 50;

var DepositionListWidget = View.extend({
    events: {
        'click .g-deposition-trigger-link': function (e) {
            var cid = $(e.currentTarget).attr('cid');
            this.trigger('g:depositionClicked', this.collection.get(cid));
        },
        'click button.g-deposition-create-button': function (e) {
            router.navigate('newdeposition', {trigger: true});
        },
        'change select.g-page-size': function (e) {
            this.collection.pageLimit = parseInt($(e.currentTarget).val());
            window.sessionStorage.setItem(`${this.collection.resourceName}.pageLimit`, this.collection.pageLimit);
            this.collection.fetch({}, true);
        },
        'click .btn-group[data-toggle="buttons-radio"] .btn': function (event) {
            $(event.currentTarget).addClass("active").siblings().removeClass("active");
            const accessLevel = $(event.currentTarget).attr('data-value');
            this.collection.level = accessLevel;
            window.sessionStorage.setItem(`${this.collection.resourceName}.level`, this.collection.level);
            this.collection.fetch({}, true);
        },
        'change input.g-deposition-checkbox': function (e) {
            var depositionId = $(e.currentTarget).closest('tr').attr('g-deposition-id');
            if ($(e.currentTarget).is(':checked')) {
                this.depositionCheckedStates[depositionId] = true;
            } else {
                delete this.depositionCheckedStates[depositionId];
            }
            this._renderData();
        },
        'click input.g-deposition-checkbox-all': function (e) {
            e.stopPropagation();
        },
        'click .g-deposition-expand': function (e) {
            e.preventDefault();
            this._toggleChildren($(e.currentTarget).closest('tr').attr('g-deposition-id'));
        },
        'click .g-deposition-more-children': function (e) {
            e.preventDefault();
            this._fetchChildren($(e.currentTarget).attr('g-parent-id'));
        },
        'click .check-menu-dropdown a.g-depositions-list-link': function (e) {
            var widget = new LinkEntryToDepositionWidget({
                el: $('#g-dialog-container'),
                parentView: this,
                depositionIds: Object.keys(this.depositionCheckedStates),
            }).on('g:hidden', function () {
                widget.destroy();
            });
        },
        'change input.g-deposition-checkbox-all': function (e) {
            // Only the page's own rows: an expanded parent can have hundreds
            // of loaded children, and checking them is a separate decision.
            if ($(e.currentTarget).is(':checked')) {
                this.collection.forEach((deposition) => { this.depositionCheckedStates[deposition.id] = true; });
            } else {
                this.depositionCheckedStates = {};
            }
            this._renderData();
        },
        'input .g-deposition-regex': 'filterDepositions',
        'click a.g-column-sortable': function (e) {
            e.preventDefault();
            var field = e.currentTarget.attributes["data-sort-by"].value
            if (this.collection.sortField === field) {
                this.collection.sortDir = this.collection.sortDir === SORT_DESC ? SORT_ASC : SORT_DESC;
            } else {
                this.collection.sortField = field;
                this.collection.sortDir = SORT_DESC;
            }
            window.sessionStorage.setItem(`${this.collection.resourceName}.sortField`, this.collection.sortField);
            window.sessionStorage.setItem(`${this.collection.resourceName}.sortDir`, this.collection.sortDir);
            this.collection.fetch({}, true);
        }
    },

    initialize: function (settings) {
        var currentUser = getCurrentUser();
        this.columns = settings.columns || this.columnEnum.COLUMN_ALL;
        this.userId = (settings.filter && !settings.allDepositionsMode) ? (settings.filter.userId ? settings.filter.userId : currentUser.id) : null;
        this.showPageSizeSelector = settings.showPageSizeSelector;
        this.showFilters = settings.showFilters;
        this.depositionCheckedStates = {};
        this.depositionHighlightStates = {};
        // depositionId -> {children, total, open, loading}; survives
        // re-renders, cleared whenever the top-level page changes.
        this.expandedStates = {};
        this.depositionsById = {};

        this.pageSizes = [25, 50, 100, 250, 500, 1000];
        this.regexFilterRequest = null;

        this.collection = new DepositionCollection();
        this.collection.updateFromSession();
        // this.collection.sortField = settings.sortField || 'created';
        // this.collection.sortDir = settings.sortDir || SORT_DESC;
        // this.collection.pageLimit = settings.pageLimit || this.collection.pageLimit;

        this.listenTo(this.collection, 'update reset', this._onDataChange);

        this._fetchWithFilter();

        this.currentView = settings.view ? settings.view : 'list';

        this.showHeader = _.has(settings, 'showHeader') ? settings.showHeader : true;
        this.showPaging = _.has(settings, 'showPaging') ? settings.showPaging : true;
        this.linkToDeposition = _.has(settings, 'linkToDeposition') ? settings.linkToDeposition : true;
        this.triggerDepositionClick = _.has(settings, 'triggerDepositionClick') ? settings.triggerDepositionClick : false;

        this.paginateWidget = new PaginateWidget({
            collection: this.collection,
            parentView: this
        });

        // Keep whatever is in the search box, or a reconnect would silently
        // swap a search for the unfiltered list under the user's query.
        this.listenTo(eventStream, 'g:eventStream.start', () => {
            this._fetchWithFilter(this.$('.g-deposition-regex-field').val());
        });
        this.render();
    },


    setSortIcons: function() {
        this.$('a.g-column-sortable i').removeClass("icon-sort-up icon-sort-down").addClass("icon-sort");
        if (this.collection.sortDir === SORT_DESC) {
            this.$(`a[data-sort-by="${this.collection.sortField}"]`).find('i').removeClass("icon-sort").addClass("icon-sort-down");
        } else {
            this.$(`a[data-sort-by="${this.collection.sortField}"]`).find('i').removeClass("icon-sort").addClass("icon-sort-up");
        }
    },

    columnEnum: defineFlags([
        'COLUMN_ACTION_CHECKBOX',
        'COLUMN_IGSN',
        'COLUMN_TITLE',
        'COLUMN_LOCAL_ID',
        'COLUMN_CREATED',
        'COLUMN_UPDATED',
        'COLUMN_STATUS'
    ], 'COLUMN_ALL'),

    render: function () {
        this.$el.html(DepositionListWidgetTemplate({
            user: getCurrentUser(),
            currentView: this.currentView,
            pageSize: this.collection.pageLimit,
            pageSizes: this.pageSizes,
            showFilters: this.showFilters,
            showPageSizeSelector: this.showPageSizeSelector
        }));
        this._renderData();

        return this;
    },

    _onDataChange: function () {
        this.depositionCheckedStates = {};
        this.expandedStates = {};
        // Every loaded deposition, top-level or child, by id.
        this.depositionsById = {};
        this.collection.forEach((deposition) => { this.depositionsById[deposition.id] = deposition; });
        this._renderData();
    },

    /**
     * The table as rendered: each top-level deposition followed, depth first,
     * by the children of whichever rows are expanded, plus a "load more" row
     * under any expansion that has not loaded all of its children yet.
     */
    _visibleRows: function () {
        const rows = [];
        const walk = (deposition, depth) => {
            const state = this.expandedStates[deposition.id];
            rows.push({
                deposition,
                depth,
                childCount: deposition.get('childCount') || 0,
                open: !!(state && state.open),
                loading: !!(state && state.loading)
            });
            if (!state || !state.open) {
                return;
            }
            state.children.forEach((child) => walk(child, depth + 1));
            const remaining = state.total - state.children.length;
            if (remaining > 0) {
                rows.push({
                    moreFor: deposition.id,
                    depth: depth + 1,
                    remaining,
                    loading: state.loading
                });
            }
        };
        this.collection.forEach((deposition) => walk(deposition, 0));
        return rows;
    },

    _toggleChildren: function (depositionId) {
        const state = this.expandedStates[depositionId];
        if (state) {
            state.open = !state.open;
            if (!state.open) {
                // Whatever is hidden must not stay checked, or "Update
                // relation" would act on rows the user can no longer see.
                this._uncheckDescendants(depositionId);
            }
            this._renderData();
        } else {
            this._fetchChildren(depositionId);
        }
    },

    _uncheckDescendants: function (depositionId) {
        const state = this.expandedStates[depositionId];
        if (!state) {
            return;
        }
        state.children.forEach((child) => {
            delete this.depositionCheckedStates[child.id];
            this._uncheckDescendants(child.id);
        });
    },

    _fetchChildren: function (depositionId) {
        const parent = this.depositionsById[depositionId];
        if (!parent) {
            return;
        }
        let state = this.expandedStates[depositionId];
        if (!state) {
            state = this.expandedStates[depositionId] = {
                children: [],
                // Advanced by what each page returned, not by what was kept,
                // so a page made up only of repeats still makes progress.
                offset: 0,
                total: parent.get('childCount') || 0,
                open: true,
                loading: false
            };
        }
        if (state.loading) {
            return;
        }
        state.loading = true;
        this._renderData();

        restRequest({
            url: 'deposition',
            data: {
                parentId: depositionId,
                childCount: true,
                level: this.collection.level,
                limit: CHILD_PAGE_SIZE,
                offset: state.offset,
                sort: 'igsn',
                sortdir: SORT_ASC
            }
        }).done((list, status, xhr) => {
            // The page may have moved on while this was in flight.
            if (this.expandedStates[depositionId] !== state) {
                return;
            }
            state.loading = false;
            state.offset += list.length;
            // Pages are by offset, so a child added earlier in IGSN order
            // since the last page shifts one already shown into this one.
            // (One removed would instead be skipped; only drafts can be
            // deleted, so that is left alone.)
            list.forEach((attrs) => {
                if (!this.depositionsById[attrs._id]) {
                    const child = new this.collection.model(attrs);
                    this.depositionsById[child.id] = child;
                    state.children.push(child);
                }
            });
            // The parent's childCount is from when the page loaded; children
            // may have been added or removed since, so trust the live total.
            const total = parseInt(xhr.getResponseHeader('girder-total-count'), 10);
            state.total = isNaN(total) ? state.children.length : total;
            parent.set('childCount', state.total, {silent: true});
            this._renderData();
        }).fail(() => {
            if (this.expandedStates[depositionId] !== state) {
                return;
            }
            // restRequest has already alerted. Don't leave a "Show more"
            // row hanging under nothing: a first page that failed collapses
            // the parent again, so clicking the arrow retries.
            state.loading = false;
            if (!state.children.length) {
                delete this.expandedStates[depositionId];
            }
            this._renderData();
        });
    },

    _renderData: function () {
        if (!this.$('.g-main-content').length) {
            // Do nothing until render has been called
            return;
        }

        if (this.collection.isEmpty()) {
            this.$('.g-main-content,.g-deposition-pagination').hide();
            this.$('.g-no-deposition-record').show();
            return;
        } else {
            this.$('.g-main-content,.g-deposition-pagination').show();
            this.$('.g-no-deposition-record').hide();
        }

        if (this.currentView === 'list') {
            const rows = this._visibleRows();
            this.$('.g-main-content').html(DepositionListTemplate({
                rows,
                showHeader: this.showHeader,
                columns: this.columns,
                columnEnum: this.columnEnum,
                linkToDeposition: this.linkToDeposition,
                triggerDepositionClick: this.triggerDepositionClick,
                formatDate: formatDate,
                DATE_SECOND: DATE_SECOND,
                depositionCheckedStates: this.depositionCheckedStates,
                depositionHighlightStates: this.depositionHighlightStates,
                anyDepositionChecked: _.find(this.depositionCheckedStates, (status) => status === true),
                allDepositionChecked: this.collection.every((deposition) => this.depositionCheckedStates[deposition.id]),
            }));
        }
        this.setSortIcons();
        // find the current access level button and set it to active
        this.$(`.btn-group[data-toggle="buttons-radio"] .btn[data-value="${this.collection.level}"]`)
          .addClass("active").siblings().removeClass("active");

        if (this.showPaging) {
            this.paginateWidget.setElement(this.$('.g-deposition-pagination')).render();
        }
    },

    filterDepositions: function () {
        if (this.regexFilterRequest) {
            clearTimeout(this.regexFilterRequest);
        }

        this.regexFilterRequest = setTimeout(() => {
            const regex = this.$('.g-deposition-regex-field').val();
            this._fetchWithFilter(regex);
            this.regexFilterRequest = null;
        }, 500);
    },

    _fetchWithFilter(regex) {
        var filter = {};
        if (this.userId) {
            filter.userId = this.userId;
        }
        if (regex) {
            // A search can be after any IGSN, child or not, so show matches
            // flat rather than only the parents among them. No childCount
            // either: expanding a matched parent would repeat its matched
            // children.
            filter.q = regex;
        } else if (this.columns & this.columnEnum.COLUMN_IGSN) {
            // The expand control lives in the IGSN cell; without that column
            // there would be no way down to the children, so stay flat.
            filter.topLevel = true;
            filter.childCount = true;
        }

        this.collection.params = filter;

        return this.collection.fetch({}, true);
    }
});

export default DepositionListWidget;
